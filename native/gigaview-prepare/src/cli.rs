use std::fs::File;
use std::io::{BufRead, BufReader};
use std::path::PathBuf;

use anyhow::{Context, Result};
use clap::Parser;

#[derive(Debug, Parser)]
#[command(name = "gigaview-prepare", about = "Prepare Gigaview cache tiles")]
pub struct Cli {
    #[arg(short = 'd', long = "database")]
    pub database: Option<PathBuf>,

    #[arg(short = 't', long = "threads", default_value_t = 2)]
    pub threads: usize,

    #[arg(short = 'F', long = "files-from")]
    pub files_from: Vec<PathBuf>,

    #[arg(short = 'p', long = "pattern")]
    pub patterns: Vec<String>,

    #[arg(long = "ignore-pattern-case")]
    pub ignore_pattern_case: bool,

    #[arg(long = "preserve-symlink-name")]
    pub preserve_symlink_name: bool,

    #[arg(long = "jpeg-quality", default_value_t = 85, value_parser = clap::value_parser!(u8).range(1..=100))]
    pub jpeg_quality: u8,

    #[arg()]
    pub rest: Vec<String>,
}

impl Cli {
    pub fn inputs(&self) -> Result<Vec<String>> {
        let mut inputs = self.rest.clone();
        for file in &self.files_from {
            let reader = BufReader::new(
                File::open(file).with_context(|| format!("could not open {}", file.display()))?,
            );
            for line in reader.lines() {
                inputs.push(line?);
            }
        }
        Ok(inputs)
    }
}
