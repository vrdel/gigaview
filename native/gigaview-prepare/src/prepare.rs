use std::collections::HashSet;
use std::ffi::c_int;
use std::fs;
use std::mem::MaybeUninit;
use std::os::raw::c_long;
use std::path::{Path, PathBuf};
use std::sync::mpsc;
use std::time::Instant;

use anyhow::{anyhow, Context, Result};
use rusqlite::Connection;

use crate::database::{
    build_file_entry, delete_tiles_for_file, find_file_entry_by_url, get_all_file_entries,
    get_file_entries_by_pattern, get_file_entry_by_url, has_complete_tile_pyramid, init_database,
    upsert_file_entry,
};
use crate::model::FileEntry;
use crate::tile::{generate_tiles, store_tiles};
use crate::url::GigaviewUrl;

const RUSAGE_SELF: c_int = 0;
const SC_PAGESIZE: c_int = 30;

#[repr(C)]
struct TimeVal {
    tv_sec: c_long,
    tv_usec: c_long,
}

#[repr(C)]
struct RUsage {
    ru_utime: TimeVal,
    ru_stime: TimeVal,
    ru_maxrss: c_long,
    ru_ixrss: c_long,
    ru_idrss: c_long,
    ru_isrss: c_long,
    ru_minflt: c_long,
    ru_majflt: c_long,
    ru_nswap: c_long,
    ru_inblock: c_long,
    ru_oublock: c_long,
    ru_msgsnd: c_long,
    ru_msgrcv: c_long,
    ru_nsignals: c_long,
    ru_nvcsw: c_long,
    ru_nivcsw: c_long,
}

extern "C" {
    fn getrusage(who: c_int, usage: *mut RUsage) -> c_int;
    fn sysconf(name: c_int) -> c_long;
}

pub fn default_database_dir() -> Result<PathBuf> {
    let home = std::env::var_os("HOME").ok_or_else(|| anyhow!("HOME is not set"))?;
    Ok(PathBuf::from(home).join(".gigaview"))
}

pub fn prepare_cache_tiles(
    database_dir: &Path,
    urls: &[GigaviewUrl],
    pattern_strings: &[String],
    ignore_pattern_case: bool,
    threads: usize,
    jpeg_quality: u8,
) -> Result<()> {
    let start = Instant::now();
    fs::create_dir_all(database_dir)
        .with_context(|| format!("could not create {}", database_dir.display()))?;
    let db_path = database_dir.join("cache.sqlite3");
    let mut conn = Connection::open(&db_path)
        .with_context(|| format!("could not open {}", db_path.display()))?;
    init_database(&conn)?;

    let mut file_entries = Vec::new();
    let mut seen = HashSet::new();
    let mut already_prepared = 0usize;
    for url in urls {
        match build_file_entry(url) {
            Ok(entry) => {
                let database_url = entry.url.database_str();
                let existing = find_file_entry_by_url(&conn, &entry.url.database_str())?;
                if let Some(existing) = existing {
                    let same_source = existing.has_same_source_metadata(&entry);
                    let complete_tiles =
                        same_source && has_complete_tile_pyramid(&conn, &existing)?;
                    if complete_tiles {
                        seen.insert(database_url);
                        already_prepared += 1;
                        continue;
                    }

                    delete_tiles_for_file(&conn, existing.file_id)?;
                }

                upsert_file_entry(&conn, &entry)?;
                let stored = get_file_entry_by_url(&conn, &entry.url.database_str())?;
                seen.insert(stored.url.database_str());
                file_entries.push(stored);
            }
            Err(error) => {
                eprintln!("Error while processing {}: {error:#}", url.str());
            }
        }
    }

    let mut pattern_entries = Vec::new();
    for pattern in pattern_strings {
        if pattern == "*" {
            pattern_entries.extend(get_all_file_entries(&conn)?);
        } else {
            pattern_entries.extend(get_file_entries_by_pattern(
                &conn,
                pattern,
                ignore_pattern_case,
            )?);
        }
    }

    for entry in &file_entries {
        seen.insert(entry.url.database_str());
    }
    for entry in pattern_entries.iter().cloned() {
        if seen.insert(entry.url.database_str()) {
            file_entries.push(entry);
        }
    }

    let mut pending_entries = Vec::new();
    for entry in file_entries {
        if has_complete_tile_pyramid(&conn, &entry)? {
            already_prepared += 1;
        } else {
            pending_entries.push(entry);
        }
    }

    println!(
        "Got {} files, generating tiles...: 1",
        pending_entries.len()
    );

    let stored_tiles = generate_and_store_tiles_parallel(&mut conn, &pending_entries, jpeg_quality);

    let discovered = urls.len() + pattern_entries.len();
    let pending = pending_entries.len();
    let prepared = pending + already_prepared;
    let skipped = discovered.saturating_sub(prepared);
    let elapsed = start.elapsed().as_secs_f64();

    println!("  database: {}", db_path.display());
    println!("  discovered: {discovered}");
    println!("  skipped: {skipped}");
    println!("  already_prepared: {already_prepared}");
    println!("  pending: {pending}");
    println!("  threads: {threads}");
    println!("  prepared: {prepared}");
    println!("  stored_tiles: {stored_tiles}");
    println!("  elapsed: {:.2}s ({:.2}m)", elapsed, elapsed / 60.0);
    if let Some(current_rss_mib) = current_rss_mib() {
        println!("  memory_current_rss_mib: {current_rss_mib:.2}");
    }
    if let Some(max_rss_mib) = max_rss_mib() {
        println!("  memory_max_rss_mib: {max_rss_mib:.2}");
    }

    Ok(())
}

fn generate_and_store_tiles_parallel(
    conn: &mut Connection,
    file_entries: &[FileEntry],
    jpeg_quality: u8,
) -> usize {
    let pending_batch_limit = rayon::current_num_threads().max(1) * 2;
    let (tx, rx) = mpsc::sync_channel(pending_batch_limit);
    let mut stored_tiles = 0usize;

    rayon::scope(|scope| {
        for entry in file_entries.iter().cloned() {
            let tx = tx.clone();
            scope.spawn(move |_| {
                let url = entry.url.str();
                let result = generate_tiles(&entry, jpeg_quality);
                let _ = tx.send((url, result));
            });
        }
        drop(tx);

        for (url, result) in rx {
            match result.and_then(|tiles| store_tiles(conn, tiles)) {
                Ok(count) => stored_tiles += count,
                Err(error) => {
                    eprintln!("Error while processing {url}: {error:#}");
                }
            }
        }
    });

    stored_tiles
}

fn current_rss_mib() -> Option<f64> {
    let statm = fs::read_to_string("/proc/self/statm").ok()?;
    let resident_pages = statm.split_whitespace().nth(1)?.parse::<f64>().ok()?;
    let page_size = unsafe { sysconf(SC_PAGESIZE) };
    if page_size <= 0 {
        return None;
    }

    Some(resident_pages * page_size as f64 / 1024.0 / 1024.0)
}

fn max_rss_mib() -> Option<f64> {
    let mut usage = MaybeUninit::<RUsage>::uninit();
    let ok = unsafe { getrusage(RUSAGE_SELF, usage.as_mut_ptr()) };
    if ok != 0 {
        return None;
    }

    let usage = unsafe { usage.assume_init() };
    if usage.ru_maxrss < 0 {
        None
    } else {
        Some(usage.ru_maxrss as f64 / 1024.0)
    }
}
