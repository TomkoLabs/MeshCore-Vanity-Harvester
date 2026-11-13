//! Metal harvesting with persistent allocations, independent chains, lossless
//! overflow replay, exact attempt counts and a mandatory device/host self-test.

use std::sync::{atomic::{AtomicBool, Ordering}, Arc};
use std::time::{Duration, Instant};

use std::ffi::c_void;
use metal::{Buffer, CommandQueue, ComputePipelineState, Device, MTLResourceOptions, MTLSize};
use curve25519_dalek::EdwardsPoint;
use crate::metal_gpu::{compile_kernel, make_pipeline};
use crate::harvest::{emit, emit_pair, fill_chain_starts, verified_pair, HarvestEvent, HarvestPolicy};
use crate::search::advance_scalar;
use crate::types::MeshCoreKeypair;

const ITERS: u64 = 256;
const CAPACITY: u32 = 4096;
const THREADS: u32 = 16384;

// Shared storage on Apple Silicon; only accessed by the host after completion.
fn upload(buffer: &Buffer, bytes: &[u8]) {
    assert!(bytes.len() <= buffer.length() as usize);
    unsafe { std::ptr::copy_nonoverlapping(bytes.as_ptr(), buffer.contents().cast(), bytes.len()); }
}
fn words_bytes(words: &[u32]) -> Vec<u8> {
    words.iter().flat_map(|word| word.to_le_bytes()).collect()
}

struct HarvestBatch {
    keys: Vec<MeshCoreKeypair>,
    attempts: u64,
    replayed: u64,
}

pub struct MetalHarvester {
    queue: CommandQueue,
    pipeline: ComputePipelineState,
    starts: Buffer,
    host_starts: Vec<u8>,
    policy_device: Buffer,
    trie: Buffer,
    output: Buffer,
    thread_count: u32,
    group_size: u64,
    policy: HarvestPolicy,
}

impl MetalHarvester {
    pub fn new(policy: HarvestPolicy) -> Result<Self, String> {
        policy.validate()?;
        let device = Device::system_default().ok_or("no Metal device; native Apple Silicon macOS required")?;
        let library = compile_kernel(&device).map_err(|e| e.to_string())?;
        let pipeline = make_pipeline(&device, &library, "vanity_harvest").map_err(|e| e.to_string())?;
        let group_size = pipeline.max_total_threads_per_threadgroup().min(128);
        if group_size == 0 { return Err("Metal pipeline supports no threads".into()); }
        let shared = MTLResourceOptions::StorageModeShared;
        let starts = device.new_buffer(THREADS as u64 * 32, shared);
        let policy_device = device.new_buffer(policy.thresholds.len() as u64 * 4, shared);
        let trie = device.new_buffer(policy.trie.len() as u64 * 4, shared);
        upload(&policy_device, &words_bytes(&policy.thresholds));
        upload(&trie, &words_bytes(&policy.trie));
        let output = device.new_buffer(16 + CAPACITY as u64 * 64, shared);
        let host_starts = vec![0; THREADS as usize * 32];
        let mut harvester = Self { queue: device.new_command_queue(), pipeline, starts, host_starts,
            policy_device, trie, output, thread_count: THREADS, group_size, policy };
        harvester.verify()?;
        Ok(harvester)
    }

    fn collect(&mut self, offset: u32, threads: u32, capacity: u32) -> Result<HarvestBatch, String> {
        assert!(threads <= THREADS && capacity <= CAPACITY && offset + threads <= THREADS);
        unsafe { std::ptr::write_bytes(self.output.contents().cast::<u8>(), 0, 16); }
        let command = self.queue.new_command_buffer();
        let encoder = command.new_compute_command_encoder();
        encoder.set_compute_pipeline_state(&self.pipeline);
        encoder.set_buffer(0, Some(&self.output), 0);
        encoder.set_buffer(1, Some(&self.starts), 0);
        encoder.set_bytes(2, 4, (&offset as *const u32).cast::<c_void>());
        encoder.set_bytes(3, 4, (&threads as *const u32).cast::<c_void>());
        encoder.set_buffer(4, Some(&self.policy_device), 0);
        encoder.set_buffer(5, Some(&self.trie), 0);
        encoder.set_bytes(6, 4, (&capacity as *const u32).cast::<c_void>());
        encoder.set_bytes(7, 8, (&ITERS as *const u64).cast::<c_void>());
        encoder.dispatch_threads(MTLSize::new(threads as u64, 1, 1), MTLSize::new(self.group_size, 1, 1));
        encoder.end_encoding();
        command.commit();
        command.wait_until_completed();
        if command.status() != metal::MTLCommandBufferStatus::Completed {
            return Err("Metal harvest command failed; check macOS GPU diagnostics".into());
        }
        let header = unsafe { std::slice::from_raw_parts(self.output.contents().cast::<u8>(), 16) };
        let count = u32::from_le_bytes(header[..4].try_into().unwrap());
        let attempts = u32::from_le_bytes(header[8..12].try_into().unwrap()) as u64;
        if count > threads || attempts > threads as u64 * ITERS || attempts < threads as u64 {
            return Err("invalid Metal harvest counters".into());
        }
        if count > capacity {
            // Discard this incomplete output and replay the SAME independent
            // starts in disjoint smaller groups. Never reseed before replay.
            if threads <= 1 { return Err("Metal harvest overflow with one thread".into()); }
            let left_count = threads / 2;
            let mut left = self.collect(offset, left_count, capacity)?;
            let right = self.collect(offset + left_count, threads - left_count, capacity)?;
            left.keys.extend(right.keys);
            left.attempts += right.attempts;
            left.replayed += right.replayed + attempts;
            if left.attempts != attempts || left.keys.len() != count as usize {
                return Err("Metal harvest overflow replay was not deterministic".into());
            }
            return Ok(left);
        }
        if count == 0 { return Ok(HarvestBatch { keys: Vec::new(), attempts, replayed: 0 }); }
        let records = unsafe { std::slice::from_raw_parts(
            self.output.contents().cast::<u8>().add(16), count as usize * 64) };
        let mut keys = Vec::with_capacity(count as usize);
        for record in records.chunks_exact(64) {
            let public: [u8; 32] = record[..32].try_into().unwrap();
            let scalar: [u8; 32] = record[32..].try_into().unwrap();
            keys.push(verified_pair(public, scalar)?);
        }
        Ok(HarvestBatch { keys, attempts, replayed: 0 })
    }

    fn verify(&mut self) -> Result<(), String> {
        // Force many matches and a one-record buffer to exercise multi-thread
        // indexing, sign bits, chain advancement, counters and overflow replay.
        let mut test_policy = self.policy.clone();
        test_policy.thresholds[1] = 2;
        upload(&self.policy_device, &words_bytes(&test_policy.thresholds));
        let mut starts = Vec::new();
        let mut expected = Vec::new();
        let mut expected_attempts = 0;
        for index in 0..8 {
            let mut scalar = [0u8; 32];
            scalar[0] = 8 * index;
            scalar[31] = 64;
            starts.extend_from_slice(&scalar);
            for _ in 0..ITERS {
                let public = EdwardsPoint::mul_base_clamped(scalar).compress().to_bytes();
                expected_attempts += 1;
                if test_policy.matches(&public) { expected.push(public); break; }
                advance_scalar(&mut scalar, 8);
            }
        }
        upload(&self.starts, &starts);
        let batch = self.collect(0, 8, 1)?;
        let mut actual: Vec<_> = batch.keys.iter().map(|key| key.public_key).collect();
        expected.sort(); actual.sort();
        if expected != actual || expected_attempts != batch.attempts || batch.replayed == 0 {
            return Err("Metal harvesting self-test failed (results, counters or overflow replay)".into());
        }
        upload(&self.policy_device, &words_bytes(&self.policy.thresholds));
        Ok(())
    }

    fn batch(&mut self) -> Result<HarvestBatch, String> {
        fill_chain_starts(&mut self.host_starts);
        upload(&self.starts, &self.host_starts);
        let batch = self.collect(0, self.thread_count, CAPACITY)?;
        for key in &batch.keys {
            if !self.policy.matches(&key.public_key) { return Err("Metal harvest filter disagrees with host".into()); }
        }
        Ok(batch)
    }
}

pub fn run_gpu(policy: HarvestPolicy, seconds: f64, stop: Arc<AtomicBool>, benchmark: bool) -> Result<(), String> {
    let mut harvester = objc::rc::autoreleasepool(|| MetalHarvester::new(policy))?;
    let start = Instant::now();
    let mut last_stats = start;
    let mut attempts = 0;
    let mut replayed_attempts = 0;
    while !stop.load(Ordering::Relaxed) && start.elapsed().as_secs_f64() < seconds {
        let batch = objc::rc::autoreleasepool(|| harvester.batch())?;
        attempts += batch.attempts;
        replayed_attempts += batch.replayed;
        if !benchmark {
            for pair in batch.keys { emit_pair(pair).map_err(|e| e.to_string())?; }
        }
        if last_stats.elapsed() >= Duration::from_secs(1) {
            emit(&HarvestEvent::Stats { attempts, elapsed_secs: start.elapsed().as_secs_f64(), replayed_attempts })
                .map_err(|e| e.to_string())?;
            last_stats = Instant::now();
        }
    }
    emit(&HarvestEvent::Done { attempts, elapsed_secs: start.elapsed().as_secs_f64(), replayed_attempts })
        .map_err(|e| e.to_string())
}
