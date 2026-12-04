mod receipt;

use std::env;
use std::fs::File;
use std::io::{self, Read};
use std::process::ExitCode;

use receipt::{Bundle, Phase};

const USAGE: &str = "Usage: gcp-origin-receipt <baseline|canary|cutover|rollback> <receipt.json|->";
const RECEIPT_LIMIT_BYTES: u64 = 1_048_576;

fn run() -> Result<(), String> {
    let args: Vec<_> = env::args_os().skip(1).collect();
    if args.len() == 1 && (args[0] == "--help" || args[0] == "-h") {
        println!("{USAGE}");
        return Ok(());
    }
    let [phase, path] = args.as_slice() else {
        return Err(USAGE.into());
    };
    let phase = Phase::parse(phase.to_str().unwrap_or_default()).ok_or(USAGE)?;
    let source: Box<dyn Read> = if path == "-" {
        Box::new(io::stdin().lock())
    } else {
        Box::new(File::open(path).map_err(|_| "cannot open receipt")?)
    };
    let mut bytes = Vec::new();
    source
        .take(RECEIPT_LIMIT_BYTES + 1)
        .read_to_end(&mut bytes)
        .map_err(|_| "cannot read receipt")?;
    if bytes.len() as u64 > RECEIPT_LIMIT_BYTES {
        return Err("receipt exceeds 1 MiB".into());
    }
    let bundle: Bundle = serde_json::from_slice(&bytes).map_err(|_| "invalid receipt JSON")?;
    bundle.verify(phase).map_err(|err| err.to_string())?;
    println!("Verified Cloud Run v2 evidence for {}", phase.name());
    Ok(())
}

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("{error}");
            ExitCode::FAILURE
        }
    }
}
