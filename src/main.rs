mod cli;
mod config;
mod daemon;
mod detect;
mod device;
mod filter;
#[cfg(feature = "gui")]
mod grid_ui;
mod map;
mod service;
mod tui;
mod zone;

use clap::Parser;

fn main() {
    let cli = cli::Cli::parse();
    if let Err(e) = cli::dispatch(cli) {
        eprintln!("[!] {e}");
        std::process::exit(1);
    }
}
