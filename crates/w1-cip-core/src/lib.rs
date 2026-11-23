//! W1-CIP Core: Systems-Level Deterministic State Engine & Merkle-DAG Ledger.
//!
//! Provides C-ABI compatible FFI entry points for Python, Node.js, and Go bindings.

pub mod dag;
pub mod merkle;
pub mod rollback;

use std::ffi::{CStr, CString};
use std::os::raw::c_char;

/// Compiled C-ABI version for stale binary detection.
pub const W1_CORE_ABI_VERSION: u32 = 2;

/// Returns the compiled C-ABI version.
#[no_mangle]
pub extern "C" fn w1_core_abi_version() -> u32 {
    W1_CORE_ABI_VERSION
}

/// Returns the deterministic source build stamp embedded at compile time.
/// Caller must free the returned string using `w1_free_string`.
#[no_mangle]
pub extern "C" fn w1_core_build_stamp() -> *mut c_char {
    let stamp = option_env!("W1_CORE_BUILD_STAMP").unwrap_or("dev");
    CString::new(stamp)
        .map(CString::into_raw)
        .unwrap_or(std::ptr::null_mut())
}

/// Computes BLAKE3 hash of an arbitrary binary buffer of explicit length `len`
/// (binary-safe: does NOT truncate at embedded NUL bytes).
/// Caller must free the returned string using `w1_free_string`.
#[no_mangle]
pub extern "C" fn w1_blake3_hash_bytes(input: *const u8, len: usize) -> *mut c_char {
    let bytes: &[u8] = if len == 0 {
        &[]
    } else if input.is_null() {
        return std::ptr::null_mut();
    } else {
        unsafe { std::slice::from_raw_parts(input, len) }
    };
    let hash = merkle::hash_bytes(bytes);
    CString::new(hash)
        .map(CString::into_raw)
        .unwrap_or(std::ptr::null_mut())
}

/// Computes BLAKE3 hash of a null-terminated UTF-8 string (legacy C-string wrapper).
/// Caller must free the returned string using `w1_free_string`.
#[no_mangle]
pub extern "C" fn w1_blake3_hash(input: *const c_char) -> *mut c_char {
    if input.is_null() {
        return std::ptr::null_mut();
    }
    let c_str = unsafe { CStr::from_ptr(input) };
    let bytes = c_str.to_bytes();
    w1_blake3_hash_bytes(bytes.as_ptr(), bytes.len())
}

/// Verifies DAG acyclicity given JSON array of [from, to] edges.
/// Returns 1 if acyclic (valid), 0 if cyclic or invalid JSON.
#[no_mangle]
pub extern "C" fn w1_dag_verify_acyclic_json(edges_json: *const c_char) -> i32 {
    if edges_json.is_null() {
        return 0;
    }
    let c_str = unsafe { CStr::from_ptr(edges_json) };
    let json_str = match c_str.to_str() {
        Ok(s) => s,
        Err(_) => return 0,
    };

    let edges: Vec<(String, String)> = match serde_json::from_str(json_str) {
        Ok(e) => e,
        Err(_) => return 0,
    };

    let mut plan = dag::PlanGraph::new();
    for (from, to) in edges {
        plan.add_node(from.as_str());
        plan.add_node(to.as_str());
        plan.add_edge(from, to);
    }

    if plan.verify_acyclic().is_ok() {
        1
    } else {
        0
    }
}

/// Frees a C-string allocated by Rust FFI.
#[no_mangle]
pub extern "C" fn w1_free_string(ptr: *mut c_char) {
    if !ptr.is_null() {
        unsafe {
            let _ = CString::from_raw(ptr);
        }
    }
}

#[cfg(test)]
mod ffi_tests {
    use super::*;

    #[test]
    fn test_w1_blake3_hash_bytes_preserves_embedded_nul() {
        let a = b"abc\x00def";
        let b = b"abc\x00xyz";

        let ptr_a = w1_blake3_hash_bytes(a.as_ptr(), a.len());
        let ptr_b = w1_blake3_hash_bytes(b.as_ptr(), b.len());
        assert!(!ptr_a.is_null() && !ptr_b.is_null());

        let hex_a = unsafe { CStr::from_ptr(ptr_a) }.to_str().unwrap().to_string();
        let hex_b = unsafe { CStr::from_ptr(ptr_b) }.to_str().unwrap().to_string();
        w1_free_string(ptr_a);
        w1_free_string(ptr_b);

        assert_eq!(hex_a.len(), 64);
        assert_eq!(hex_b.len(), 64);
        assert_ne!(hex_a, hex_b);
    }

    #[test]
    fn test_w1_blake3_hash_bytes_handles_empty_slice() {
        let ptr = w1_blake3_hash_bytes(std::ptr::null(), 0);
        assert!(!ptr.is_null());
        let hex = unsafe { CStr::from_ptr(ptr) }.to_str().unwrap().to_string();
        w1_free_string(ptr);
        assert_eq!(hex, merkle::hash_bytes(b""));
    }

    #[test]
    fn test_core_abi_and_build_stamp() {
        assert_eq!(w1_core_abi_version(), W1_CORE_ABI_VERSION);
        let ptr = w1_core_build_stamp();
        assert!(!ptr.is_null());
        let stamp = unsafe { CStr::from_ptr(ptr) }.to_str().unwrap().to_string();
        w1_free_string(ptr);
        assert!(!stamp.is_empty());
    }
}
