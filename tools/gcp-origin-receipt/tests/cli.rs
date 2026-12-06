use std::io::Write;
use std::process::{Command, Output, Stdio};

const SYNTHETIC_BASELINE: &[u8] = include_bytes!("fixtures/baseline.json");

fn stdin_run(phase: &str, input: &[u8]) -> Output {
    let mut child = Command::new(env!("CARGO_BIN_EXE_gcp-origin-receipt"))
        .args([phase, "-"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("start verifier");
    child
        .stdin
        .take()
        .expect("capture stdin")
        .write_all(input)
        .expect("send receipt");
    child.wait_with_output().expect("read verifier output")
}

#[test]
fn stdin_reports_only_the_verified_phase() {
    let output = stdin_run("baseline", SYNTHETIC_BASELINE);
    assert!(output.status.success());
    assert_eq!(
        output.stdout,
        b"Verified Cloud Run v2 evidence for baseline\n"
    );
    assert!(output.stderr.is_empty());
}

#[test]
fn invalid_stdin_fails_without_printing_the_input() {
    let output = stdin_run(
        "baseline",
        br#"{"scope":{"unexpectedPrivateField":"marker"}}"#,
    );
    assert_eq!(output.status.code(), Some(1));
    assert!(output.stdout.is_empty());
    assert_eq!(output.stderr, b"invalid receipt JSON\n");
}
