//! GPU-only pacing after completed, accounted batches. CPU search never enters here.
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};
use crate::harvest::HarvestEvent;
use crate::types::MeshCoreKeypair;

const MAX_WAIT_CREDIT: Duration = Duration::from_millis(150);
const MAX_CREDITED_WORK: Duration = Duration::from_secs(2);

pub(crate) struct HarvestBatch {
    pub keys: Vec<MeshCoreKeypair>,
    pub attempts: u64,
    pub replayed: u64,
}

pub fn pause_for(work: Duration, duty: u8) -> Duration {
    assert!((1..=100).contains(&duty));
    // Keep the existing full-speed path free of waits (and rounding error).
    if duty == 100 { Duration::ZERO }
    else { work.mul_f64((100.0 - duty as f64) / duty as f64) }
}

struct WaitCredit {
    remaining: Duration,
    limit: Duration,
}

impl WaitCredit {
    fn new(duty: u8) -> Self {
        // Absorb a ~100 ms late wakeup, while limiting work paid for by a
        // single stall even when the configured duty is close to 100%.
        Self {
            remaining: Duration::ZERO,
            limit: MAX_WAIT_CREDIT.min(pause_for(MAX_CREDITED_WORK, duty)),
        }
    }

    fn spend(&mut self, budget: Duration) -> Duration {
        let used = self.remaining.min(budget);
        self.remaining -= used;
        budget - used
    }

    fn credit_overshoot(&mut self, requested: Duration, elapsed: Duration) {
        let overshoot = elapsed.saturating_sub(requested);
        self.remaining = self.remaining.saturating_add(overshoot).min(self.limit);
    }
}

fn wait_until(stop: &AtomicBool, until: Instant) {
    while !stop.load(Ordering::Relaxed) {
        let remaining = until.saturating_duration_since(Instant::now());
        if remaining.is_zero() { break; }
        // stdin-stop sets the flag then unparks this thread. A token arriving
        // just before park is retained; spurious wakeups recheck the deadline.
        std::thread::park_timeout(remaining);
    }
}

pub(crate) fn run_batches(
    seconds: f64, stop: &AtomicBool, benchmark: bool, duty: u8,
    mut batch: impl FnMut() -> Result<HarvestBatch, String>,
    mut emit: impl FnMut(HarvestEvent) -> Result<(), String>,
) -> Result<(), String> {
    if !(1..=100).contains(&duty) { return Err("GPU duty must be in 1..100".into()); }
    let start = Instant::now();
    let deadline = start + Duration::from_secs_f64(seconds);
    let mut last_stats = start;
    let (mut attempts, mut replayed_attempts) = (0, 0);
    let mut credit = WaitCredit::new(duty);
    let (mut requested_wait_total, mut actual_wait_total) = (Duration::ZERO, Duration::ZERO);
    let mut waits_completed = 0;
    emit(HarvestEvent::GpuReady { duty_percent: duty })?;
    while !stop.load(Ordering::Relaxed) && Instant::now() < deadline {
        let work_start = Instant::now();
        let completed = batch()?;
        attempts += completed.attempts;
        replayed_attempts += completed.replayed;
        if !benchmark {
            for pair in completed.keys {
                emit(HarvestEvent::Match { public_key: hex::encode_upper(pair.public_key),
                                          private_key: hex::encode_upper(pair.private_key) })?;
            }
        }
        let work = work_start.elapsed();
        let pause = credit.spend(pause_for(work, duty));
        if !pause.is_zero() {
            // Matches and counters reach the supervisor BEFORE sleeping; a
            // graceful stop emits Done with the same totals, never a replay.
            last_stats = Instant::now();
            emit(HarvestEvent::Pacing { attempts, elapsed_secs: start.elapsed().as_secs_f64(),
                replayed_attempts, batch_seconds: work.as_secs_f64(), pause_seconds: pause.as_secs_f64(),
                waits_completed, requested_wait_seconds_total: requested_wait_total.as_secs_f64(),
                actual_wait_seconds_total: actual_wait_total.as_secs_f64() })?;
            // Exclude progress serialization/IPC and clip the request to the
            // campaign deadline before comparing it with actual parked time.
            let wait_start = Instant::now();
            let requested = pause.min(deadline.saturating_duration_since(wait_start));
            if !requested.is_zero() {
                wait_until(stop, wait_start + requested);
                let actual = wait_start.elapsed();
                credit.credit_overshoot(requested, actual);
                requested_wait_total += requested;
                actual_wait_total += actual;
                waits_completed += 1;
            }
        } else if last_stats.elapsed() >= Duration::from_secs(1) {
            emit(HarvestEvent::Stats { attempts, elapsed_secs: start.elapsed().as_secs_f64(), replayed_attempts })?;
            last_stats = Instant::now();
        }
    }
    emit(HarvestEvent::Done { attempts, elapsed_secs: start.elapsed().as_secs_f64(), replayed_attempts })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::{Arc, mpsc};

    #[test]
    fn formula_and_full_speed() {
        assert_eq!(pause_for(Duration::from_millis(350), 70), Duration::from_millis(150));
        assert_eq!(pause_for(Duration::from_secs(1), 1), Duration::from_secs(99));
        assert_eq!(pause_for(Duration::from_secs(100), 100), Duration::ZERO);
    }

    #[test]
    fn repeated_late_wakeups_converge_to_the_configured_duty() {
        let work = Duration::from_millis(22);
        let nominal_pause = pause_for(work, 90);
        assert!((Duration::from_millis(2)..Duration::from_millis(3)).contains(&nominal_pause));
        let overshoot = Duration::from_millis(100);
        let mut credit = WaitCredit::new(90);
        let mut time_waiting = Duration::ZERO;
        let mut waits = 0;
        let batches = 20_000;
        for completed in 1..=batches {
            let pause = credit.spend(nominal_pause);
            if !pause.is_zero() {
                let actual = pause + overshoot;
                credit.credit_overshoot(pause, actual);
                time_waiting += actual;
                waits += 1;
            }
            assert!(credit.remaining <= MAX_WAIT_CREDIT);
            // Each bit of granted credit is spent once. None of this latency
            // is discarded by a cap that would keep forcing a wait per batch.
            assert_eq!(time_waiting, nominal_pause * completed + credit.remaining);
        }
        assert!(waits > 100 && waits < batches / 20);
        let time_working = work * batches;
        let fraction = time_working.as_secs_f64() / (time_working + time_waiting).as_secs_f64();
        assert!((fraction - 0.90).abs() < 0.0002, "actual duty: {fraction}");
    }

    #[test]
    fn a_long_stall_can_only_pay_for_bounded_work() {
        for (duty, limit) in [(90, MAX_WAIT_CREDIT), (99, pause_for(MAX_CREDITED_WORK, 99))] {
            let mut credit = WaitCredit::new(duty);
            let requested = Duration::from_millis(2);
            credit.credit_overshoot(requested, Duration::from_secs(600));
            assert_eq!(credit.remaining, limit);
            assert!(credit.spend(limit).is_zero());
            assert_eq!(credit.spend(requested), requested);
            credit.credit_overshoot(requested, Duration::from_millis(1));
            assert_eq!(credit.spend(requested), requested);
        }
    }

    #[test]
    fn stop_interrupts_long_pause_after_accounting_every_completed_batch() {
        let stop = Arc::new(AtomicBool::new(false));
        let control = Arc::clone(&stop);
        let (send, receive) = mpsc::channel();
        let worker = std::thread::spawn(move || {
            let mut batches = 0;
            let mut events = Vec::new();
            run_batches(60., &stop, false, 1, || {
                batches += 1;
                std::thread::sleep(Duration::from_millis(30));
                Ok(HarvestBatch { attempts: 123, replayed: 7, keys: vec![MeshCoreKeypair {
                    public_key: [1;32], private_key: [2;64] }] })
            }, |event| {
                if matches!(event, HarvestEvent::Pacing { .. }) { send.send(()).unwrap(); }
                events.push(event); Ok(())
            }).unwrap();
            (batches, events)
        });
        receive.recv_timeout(Duration::from_secs(2)).unwrap();
        // Let the worker enter its ~3 second pause before requesting release.
        std::thread::sleep(Duration::from_millis(20));
        let sent = Instant::now();
        control.store(true, Ordering::Relaxed);
        worker.thread().unpark();
        let (batches, events) = worker.join().unwrap();
        assert!(sent.elapsed() < Duration::from_millis(250));
        assert_eq!(batches, 1);
        assert!(matches!(events.as_slice(), [HarvestEvent::GpuReady { duty_percent: 1 },
            HarvestEvent::Match { .. }, HarvestEvent::Pacing { attempts: 123, replayed_attempts: 7,
                waits_completed: 0, requested_wait_seconds_total: 0.0, actual_wait_seconds_total: 0.0, .. },
            HarvestEvent::Done { attempts: 123, replayed_attempts: 7, .. }]));
    }

    #[test]
    fn full_speed_has_no_pacing_and_stop_at_boundary_never_launches_another_batch() {
        let stop = AtomicBool::new(false);
        let mut count = 0;
        run_batches(60., &stop, true, 100, || {
            count += 1; stop.store(true, Ordering::Relaxed);
            Ok(HarvestBatch { attempts: 321, replayed: 0, keys: Vec::new() })
        }, |event| {
            assert!(!matches!(event, HarvestEvent::Pacing { .. }));
            if let HarvestEvent::Done { attempts, .. } = event { assert_eq!(attempts, 321); }
            Ok(())
        }).unwrap();
        assert_eq!(count, 1);
    }

    #[test]
    fn pause_is_bounded_by_campaign_deadline() {
        let start = Instant::now();
        run_batches(0.1, &AtomicBool::new(false), true, 1, || {
            std::thread::sleep(Duration::from_millis(20));
            Ok(HarvestBatch { attempts: 1, replayed: 0, keys: Vec::new() })
        }, |_| Ok(())).unwrap();
        assert!(start.elapsed() < Duration::from_millis(500));
    }
}
