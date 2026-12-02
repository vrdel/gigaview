use std::path::Path;

use anyhow::{Context, Result};
use regex::{Regex, RegexBuilder};
use walkdir::{DirEntry, WalkDir};

use crate::url::GigaviewUrl;

pub fn compile_patterns(patterns: &[String], ignore_case: bool) -> Result<Vec<Regex>> {
    patterns
        .iter()
        .filter(|pattern| pattern.as_str() != "*")
        .map(|pattern| {
            RegexBuilder::new(pattern)
                .case_insensitive(ignore_case)
                .build()
                .with_context(|| format!("invalid regex pattern {pattern:?}"))
        })
        .collect()
}

pub fn collect_urls(
    inputs: &[String],
    patterns: &[Regex],
    preserve_symlink_name: bool,
) -> Result<Vec<GigaviewUrl>> {
    let mut urls = Vec::new();
    for input in inputs {
        if GigaviewUrl::is_url(input) {
            urls.push(GigaviewUrl::from_url_string(input)?);
            continue;
        }

        let path = Path::new(input);
        if !path.exists() {
            println!("Filesystem::generate_jpeg_file_list(): {input} does not exist");
            continue;
        }

        if path.is_dir() {
            for entry in WalkDir::new(path).into_iter().filter_entry(should_descend) {
                let entry = entry?;
                if entry.file_type().is_file() && is_supported_image_path(entry.path()) {
                    urls.push(GigaviewUrl::from_filename(
                        &entry.path().to_string_lossy(),
                        preserve_symlink_name,
                    )?);
                }
            }
        } else if is_supported_image_path(path) {
            urls.push(GigaviewUrl::from_filename(input, preserve_symlink_name)?);
        }
    }

    if patterns.is_empty() {
        Ok(urls)
    } else {
        Ok(urls
            .into_iter()
            .filter(|url| matches_patterns(url, patterns))
            .collect())
    }
}

fn should_descend(entry: &DirEntry) -> bool {
    let name = entry.file_name().to_string_lossy();
    name != ".thumbnails" && name != ".xvpics"
}

fn is_supported_image_path(path: &Path) -> bool {
    let Some(ext) = path.extension().and_then(|ext| ext.to_str()) else {
        return false;
    };
    matches!(
        ext.to_ascii_lowercase().as_str(),
        "jpg" | "jpeg" | "png" | "gif" | "bmp" | "tif" | "tiff" | "webp" | "gigaview"
    )
}

fn matches_patterns(url: &GigaviewUrl, patterns: &[Regex]) -> bool {
    patterns.is_empty()
        || patterns
            .iter()
            .any(|pattern| pattern.is_match(&url.database_str()) || pattern.is_match(&url.str()))
}
