//! GPU-only pacing after completed, accounted batches. CPU search never enters here.
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};
use crate::harvest::HarvestEvent;
use crate::types::MeshCoreKeypair;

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
        let pause = pause_for(work, duty);
        if !pause.is_zero() {
            // Matches and counters reach the supervisor BEFORE sleeping; a
            // graceful stop emits Done with the same totals, never a replay.
            emit(HarvestEvent::Pacing { attempts, elapsed_secs: start.elapsed().as_secs_f64(),
                replayed_attempts, batch_seconds: work.as_secs_f64(), pause_seconds: pause.as_secs_f64() })?;
            wait_until(stop, (Instant::now() + pause).min(deadline));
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
            HarvestEvent::Match { .. }, HarvestEvent::Pacing { attempts: 123, replayed_attempts: 7, .. },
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
