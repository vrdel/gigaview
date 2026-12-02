use std::collections::HashSet;
use std::fs;

use anyhow::{Context, Result};
use regex::RegexBuilder;
use rusqlite::{params, Connection, OptionalExtension};

use crate::image_io::image_dimensions;
use crate::model::{FileEntry, TILE_SIZE};
use crate::url::GigaviewUrl;

pub fn init_database(conn: &Connection) -> Result<()> {
    conn.execute_batch(
        "
        PRAGMA journal_mode=WAL;
        PRAGMA synchronous=NORMAL;
        PRAGMA foreign_keys=ON;
        CREATE TABLE IF NOT EXISTS files (
          file_id      INTEGER PRIMARY KEY AUTOINCREMENT,
          url          TEXT NOT NULL UNIQUE,
          mtime_ns     INTEGER NOT NULL,
          size_bytes   INTEGER NOT NULL,
          width        INTEGER NOT NULL,
          height       INTEGER NOT NULL,
          image_format TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS tiles (
          file_id    INTEGER NOT NULL,
          scale      INTEGER NOT NULL,
          x          INTEGER NOT NULL,
          y          INTEGER NOT NULL,
          width      INTEGER NOT NULL,
          height     INTEGER NOT NULL,
          jpeg_bytes BLOB NOT NULL,
          PRIMARY KEY (file_id, scale, x, y),
          FOREIGN KEY (file_id) REFERENCES files(file_id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_tiles_file_scale ON tiles(file_id, scale);
        ",
    )?;
    Ok(())
}

pub fn build_file_entry(url: &GigaviewUrl) -> Result<FileEntry> {
    let path = url
        .stdio_name()
        .ok_or_else(|| anyhow::anyhow!("only local file URLs are supported for image loading"))?;
    let metadata = fs::metadata(path).with_context(|| format!("could not stat {path}"))?;
    let (width, height) = image_dimensions(path)?;
    let image_format = std::path::Path::new(path)
        .extension()
        .and_then(|ext| ext.to_str())
        .unwrap_or("unknown")
        .to_ascii_lowercase();

    Ok(FileEntry {
        file_id: 0,
        url: url.clone(),
        size_bytes: metadata.len() as i64,
        mtime_ns: file_mtime_ns(&metadata),
        width,
        height,
        image_format,
    })
}

pub fn upsert_file_entry(conn: &Connection, entry: &FileEntry) -> Result<()> {
    conn.execute(
        "
        INSERT INTO files (url, mtime_ns, size_bytes, width, height, image_format)
        VALUES (?1, ?2, ?3, ?4, ?5, ?6)
        ON CONFLICT(url) DO UPDATE SET
          mtime_ns = excluded.mtime_ns,
          size_bytes = excluded.size_bytes,
          width = excluded.width,
          height = excluded.height,
          image_format = excluded.image_format
        ",
        params![
            entry.url.database_str(),
            entry.mtime_ns,
            entry.size_bytes,
            entry.width as i64,
            entry.height as i64,
            entry.image_format,
        ],
    )?;
    Ok(())
}

pub fn get_file_entry_by_url(conn: &Connection, url: &str) -> Result<FileEntry> {
    conn.query_row(
        "SELECT file_id, url, mtime_ns, size_bytes, width, height, image_format FROM files WHERE url = ?1",
        [url],
        row_to_file_entry,
    )
    .with_context(|| format!("could not fetch stored file entry for {url}"))
}

pub fn find_file_entry_by_url(conn: &Connection, url: &str) -> Result<Option<FileEntry>> {
    conn.query_row(
        "SELECT file_id, url, mtime_ns, size_bytes, width, height, image_format FROM files WHERE url = ?1",
        [url],
        row_to_file_entry,
    )
    .optional()
    .with_context(|| format!("could not query stored file entry for {url}"))
}

pub fn get_all_file_entries(conn: &Connection) -> Result<Vec<FileEntry>> {
    let mut stmt = conn.prepare(
        "SELECT file_id, url, mtime_ns, size_bytes, width, height, image_format FROM files",
    )?;
    let rows = stmt.query_map([], row_to_file_entry)?;
    rows.collect::<rusqlite::Result<Vec<_>>>()
        .map_err(Into::into)
}

pub fn get_file_entries_by_pattern(
    conn: &Connection,
    pattern: &str,
    ignore_case: bool,
) -> Result<Vec<FileEntry>> {
    let regex = RegexBuilder::new(pattern)
        .case_insensitive(ignore_case)
        .build()
        .with_context(|| format!("invalid regex pattern {pattern:?}"))?;
    Ok(get_all_file_entries(conn)?
        .into_iter()
        .filter(|entry| regex.is_match(&entry.url.str()))
        .collect())
}

pub fn delete_tiles_for_file(conn: &Connection, file_id: i64) -> Result<()> {
    conn.execute("DELETE FROM tiles WHERE file_id = ?1", [file_id])?;
    Ok(())
}

pub fn has_complete_tile_pyramid(conn: &Connection, entry: &FileEntry) -> Result<bool> {
    let mut stmt = conn.prepare("SELECT scale, x, y FROM tiles WHERE file_id = ?1")?;
    let rows = stmt.query_map([entry.file_id], |row| {
        Ok((
            row.get::<_, i32>(0)?,
            row.get::<_, u32>(1)?,
            row.get::<_, u32>(2)?,
        ))
    })?;
    let stored = rows.collect::<rusqlite::Result<HashSet<_>>>()?;

    let expected = expected_tile_positions(entry);
    Ok(stored.len() == expected.len() && expected.iter().all(|tile| stored.contains(tile)))
}

fn row_to_file_entry(row: &rusqlite::Row<'_>) -> rusqlite::Result<FileEntry> {
    let url: String = row.get(1)?;
    Ok(FileEntry {
        file_id: row.get(0)?,
        url: GigaviewUrl::from_database_url(&url).map_err(|err| {
            rusqlite::Error::FromSqlConversionFailure(
                1,
                rusqlite::types::Type::Text,
                Box::new(std::io::Error::new(
                    std::io::ErrorKind::InvalidData,
                    err.to_string(),
                )),
            )
        })?,
        mtime_ns: row.get(2)?,
        size_bytes: row.get(3)?,
        width: row.get::<_, i64>(4)? as u32,
        height: row.get::<_, i64>(5)? as u32,
        image_format: row.get(6)?,
    })
}

#[cfg(unix)]
fn file_mtime_ns(metadata: &fs::Metadata) -> i64 {
    use std::os::unix::fs::MetadataExt;
    metadata.mtime() * 1_000_000_000 + metadata.mtime_nsec()
}

#[cfg(not(unix))]
fn file_mtime_ns(metadata: &fs::Metadata) -> i64 {
    metadata
        .modified()
        .ok()
        .and_then(|time| time.duration_since(std::time::UNIX_EPOCH).ok())
        .map(|duration| duration.as_nanos() as i64)
        .unwrap_or(0)
}

fn expected_tile_positions(entry: &FileEntry) -> Vec<(i32, u32, u32)> {
    let mut positions = Vec::new();
    for scale in 0..=entry.thumbnail_scale() {
        let width = ceil_div_u32(entry.width, pow2_u32(scale)).max(1);
        let height = ceil_div_u32(entry.height, pow2_u32(scale)).max(1);
        let tile_count_x = ceil_div_u32(width, TILE_SIZE);
        let tile_count_y = ceil_div_u32(height, TILE_SIZE);
        for y in 0..tile_count_y {
            for x in 0..tile_count_x {
                positions.push((scale, x, y));
            }
        }
    }
    positions
}

fn pow2_u32(scale: i32) -> u32 {
    1u32 << scale
}

fn ceil_div_u32(a: u32, b: u32) -> u32 {
    (a + b - 1) / b
}
