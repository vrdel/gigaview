mod cli;
mod database;
mod discovery;
mod image_io;
mod model;
mod prepare;
mod tile;
mod url;

use anyhow::Result;
use clap::Parser;

use crate::cli::Cli;
use crate::discovery::{collect_urls, compile_patterns};
use crate::prepare::{default_database_dir, prepare_cache_tiles};

fn main() -> Result<()> {
    let cli = Cli::parse();
    let database_dir = cli.database.clone().unwrap_or(default_database_dir()?);
    let inputs = cli.inputs()?;

    let patterns = compile_patterns(&cli.patterns, cli.ignore_pattern_case)?;
    println!("Scanning directories... ");
    let urls = collect_urls(&inputs, &patterns, cli.preserve_symlink_name)?;
    print!("{} files found.", urls.len());
    println!();

    if urls.is_empty() && cli.patterns.is_empty() {
        anyhow::bail!("gigaview.prepare: Error: No URLs or patterns given");
    }

    if cli.threads > 0 {
        let _ = rayon::ThreadPoolBuilder::new()
            .num_threads(cli.threads)
            .build_global();
    }

    println!("Using database: {}", database_dir.display());
    prepare_cache_tiles(
        &database_dir,
        &urls,
        &cli.patterns,
        cli.ignore_pattern_case,
        cli.threads,
        cli.jpeg_quality,
    )
}
