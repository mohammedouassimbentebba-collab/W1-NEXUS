//! Aerospace-grade Copy-on-Write (CoW) transactional state management for W1-CIP.
//!
//! Provides O(1) atomic rollbacks upon peer challenge failure or test regression.

use std::collections::HashMap;
use std::sync::{Arc, RwLock};

/// Immutable state branch represented by an Arc-wrapped map.
type StateBranch = Arc<HashMap<String, String>>;

/// Unified internal state protected by a single RwLock to guarantee atomic
/// snapshot/rollback transitions without cross-lock race conditions.
struct InnerState {
    current: StateBranch,
    snapshots: Vec<StateBranch>,
}

/// Transactional state manager providing instant snapshotting and atomic rollback.
pub struct TransactionalStateEngine {
    inner: Arc<RwLock<InnerState>>,
}

impl Default for TransactionalStateEngine {
    fn default() -> Self {
        Self::new()
    }
}

impl TransactionalStateEngine {
    pub fn new() -> Self {
        Self {
            inner: Arc::new(RwLock::new(InnerState {
                current: Arc::new(HashMap::new()),
                snapshots: Vec::new(),
            })),
        }
    }

    /// Captures an O(1) atomic snapshot of the current state before executing speculative changes.
    pub fn snapshot(&self) -> usize {
        let mut guard = self.inner.write().unwrap_or_else(|e| e.into_inner());
        let current = Arc::clone(&guard.current);
        guard.snapshots.push(current);
        guard.snapshots.len() - 1
    }

    /// Applies a key-value mutation by cloning the Arc pointer (Copy-on-Write).
    pub fn set(&self, key: impl Into<String>, value: impl Into<String>) {
        let mut guard = self.inner.write().unwrap_or_else(|e| e.into_inner());
        let mut new_map = (*guard.current).clone();
        new_map.insert(key.into(), value.into());
        guard.current = Arc::new(new_map);
    }

    /// Retrieves a value from the current state.
    pub fn get(&self, key: &str) -> Option<String> {
        let guard = self.inner.read().unwrap_or_else(|e| e.into_inner());
        guard.current.get(key).cloned()
    }

    /// Performs an O(1) atomic rollback to the specified snapshot index.
    pub fn rollback_to(&self, snapshot_id: usize) -> bool {
        let mut guard = self.inner.write().unwrap_or_else(|e| e.into_inner());
        if let Some(target_snapshot) = guard.snapshots.get(snapshot_id).cloned() {
            guard.current = target_snapshot;
            true
        } else {
            false
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::thread;

    #[test]
    fn test_atomic_rollback_on_regression() {
        let engine = TransactionalStateEngine::new();
        engine.set("file_a.rs", "fn valid() {}");

        // 1. Take snapshot before agent edit
        let snap_id = engine.snapshot();

        // 2. Speculative agent mutation (e.g. introduces regression)
        engine.set("file_a.rs", "fn broken_syntax(");
        assert_eq!(
            engine.get("file_a.rs").unwrap(),
            "fn broken_syntax("
        );

        // 3. Challenge failed -> Execute instant O(1) rollback
        assert!(engine.rollback_to(snap_id));
        assert_eq!(
            engine.get("file_a.rs").unwrap(),
            "fn valid() {}"
        );
    }

    #[test]
    fn test_concurrent_snapshot_and_rollback_atomic() {
        let engine = Arc::new(TransactionalStateEngine::new());
        engine.set("seed", "v0");
        let base_snap = engine.snapshot();

        let mut handles = Vec::new();
        for tid in 0..8 {
            let eng = Arc::clone(&engine);
            handles.push(thread::spawn(move || {
                for step in 0..100 {
                    let s = eng.snapshot();
                    eng.set(format!("k_{tid}"), format!("v_{step}"));
                    if step % 3 == 0 {
                        assert!(eng.rollback_to(s));
                    } else if step % 5 == 0 {
                        assert!(eng.rollback_to(base_snap));
                    }
                }
            }));
        }

        for h in handles {
            h.join().expect("worker thread panicked");
        }
        assert!(engine.rollback_to(base_snap));
        assert_eq!(engine.get("seed").as_deref(), Some("v0"));
    }
}
