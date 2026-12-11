// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

//! Limit the rebuild's temporary allocations independently of the size of
//! the persistent card cache. Memory availability can change between batches.

const MIB: u64 = 1 << 20;

pub(super) fn batch_rows(bytes_per_row: usize) -> usize {
    rows_for_memory(bytes_per_row, available_bytes())
}

fn rows_for_memory(bytes_per_row: usize, available: Option<u64>) -> usize {
    // Leave room for the growing resident state, other applications and
    // allocations outside the model. Keep a small batch under pressure.
    let budget = available.map_or(256 * MIB, |free| free / 8);
    (budget / bytes_per_row as u64).clamp(128, 16_384) as usize
}

#[cfg(target_os = "macos")]
fn available_bytes() -> Option<u64> {
    use std::sync::OnceLock;

    // Keep a single send right for the lifetime of the process.
    static HOST: OnceLock<libc::mach_port_t> = OnceLock::new();
    // SAFETY: the Mach call receives a writable statistics buffer with its
    // length in integer_t units. The fields below are in the first revision.
    unsafe {
        // libc recommends a separate Mach crate for this one binding.
        #[allow(deprecated)]
        let host = *HOST.get_or_init(|| libc::mach_host_self());
        let mut stats: libc::vm_statistics64 = std::mem::zeroed();
        let mut count = libc::HOST_VM_INFO64_COUNT;
        let result = libc::host_statistics64(
            host,
            libc::HOST_VM_INFO64,
            std::ptr::addr_of_mut!(stats).cast(),
            &mut count,
        );
        let page_size = libc::sysconf(libc::_SC_PAGESIZE);
        if result != libc::KERN_SUCCESS || count < 3 || page_size <= 0 {
            return None;
        }
        // Inactive pages approximate the memory the OS can reclaim.
        Some((u64::from(stats.free_count) + u64::from(stats.inactive_count)) * page_size as u64)
    }
}

#[cfg(target_os = "windows")]
fn available_bytes() -> Option<u64> {
    use windows::Win32::System::SystemInformation::GlobalMemoryStatusEx;
    use windows::Win32::System::SystemInformation::MEMORYSTATUSEX;

    let mut status = MEMORYSTATUSEX {
        dwLength: std::mem::size_of::<MEMORYSTATUSEX>() as u32,
        ..Default::default()
    };
    // SAFETY: the structure is initialized and dwLength describes its size.
    unsafe { GlobalMemoryStatusEx(&mut status).ok()? };
    Some(status.ullAvailPhys)
}

#[cfg(target_os = "linux")]
fn available_bytes() -> Option<u64> {
    use std::fs::read_to_string;

    let info = read_to_string("/proc/meminfo").ok()?;
    let available = info
        .lines()
        .find_map(|line| line.strip_prefix("MemAvailable:"))?;
    let bytes = available
        .split_whitespace()
        .next()?
        .parse::<u64>()
        .ok()?
        .checked_mul(1024)?;
    // A container's cgroup v2 limit can be much lower than host memory.
    let limit = read_to_string("/sys/fs/cgroup/memory.max")
        .ok()
        .and_then(|v| v.trim().parse::<u64>().ok());
    let used = read_to_string("/sys/fs/cgroup/memory.current")
        .ok()
        .and_then(|v| v.trim().parse::<u64>().ok());
    Some(
        limit
            .zip(used)
            .map_or(bytes, |(limit, used)| bytes.min(limit.saturating_sub(used))),
    )
}

#[cfg(not(any(target_os = "macos", target_os = "windows", target_os = "linux")))]
fn available_bytes() -> Option<u64> {
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rwkv_rebuild_bounds_scratch_by_memory_and_model_size() {
        let big = 128 * 1024;
        assert_eq!(rows_for_memory(big, Some(0)), 128);
        assert_eq!(rows_for_memory(big, Some(512 * MIB)), 512);
        assert_eq!(rows_for_memory(big, Some(4096 * MIB)), 4096);
        assert_eq!(rows_for_memory(big / 2, Some(4096 * MIB)), 8192);
        assert_eq!(rows_for_memory(big, None), 2048);
        assert_eq!(rows_for_memory(big, Some(u64::MAX)), 16_384);
    }
}
