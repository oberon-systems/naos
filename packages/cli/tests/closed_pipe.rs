use std::io::pipe;
use std::path::Path;
use std::process::{Command, Stdio};

use serde_json::json;
use wiremock::matchers::{method, path};
use wiremock::{Mock, MockServer, ResponseTemplate};

fn closed() -> Stdio {
    let (_, writer) = pipe().expect("pipe");
    writer.into()
}

fn naos_cli(state: &Path) -> Command {
    let mut command = Command::new(env!("CARGO_BIN_EXE_naos-cli"));
    command
        .env_clear()
        .env("XDG_STATE_HOME", state)
        .stdin(Stdio::null());
    command
}

#[tokio::test]
async fn a_command_that_worked_succeeds_when_its_reader_has_left() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .and(path("/api/v1/auth/login"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({
            "credential": "alpha", "key": "beef", "expires_at": 4_000_000_000_i64,
            "must_change": false
        })))
        .mount(&server)
        .await;
    let dir = tempfile::tempdir().expect("tempdir");
    let password = dir.path().join("password");
    std::fs::write(&password, "alpha-password\n").expect("password");
    let output = naos_cli(dir.path())
        .args(["login", "--user", "alpha", "--password-stdin", "--api"])
        .arg(server.uri())
        .stdin(std::fs::File::open(&password).expect("open"))
        .stdout(closed())
        .output()
        .expect("run");
    assert_eq!(String::from_utf8_lossy(&output.stderr), "");
    assert_eq!(output.status.code(), Some(0));
    assert!(dir.path().join("naos-cli/session.json").exists());
}

#[test]
fn a_command_that_failed_still_fails_when_its_reader_has_left() {
    let dir = tempfile::tempdir().expect("tempdir");
    let status = naos_cli(dir.path())
        .arg("whoami")
        .stdout(closed())
        .stderr(closed())
        .status()
        .expect("run");
    assert_eq!(status.code(), Some(1));
}
