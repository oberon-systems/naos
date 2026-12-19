use std::collections::BTreeMap;
use std::os::unix::fs::PermissionsExt;

use tempfile::TempDir;
use tokio::io::{AsyncBufReadExt as _, AsyncWriteExt as _};

use super::*;
use crate::libs::api::{RunCredential, RunStatus};
use crate::libs::sandbox::BRANCH_DIR;
use crate::libs::shell::{ShellRequest, ShellResponse};
use crate::libs::testing::{desired_run, digest_of, ext4_image, FakeSource};

const IMAGE: &[u8] = b"qcow2-alpha";
const FAKE_QEMU_IMG: &str = "#!/bin/sh\n\
case \"$1\" in\n\
  info) echo '{\"format\": \"qcow2\", \"virtual-size\": 1048576}' ;;\n\
  create) : > \"$4\" ;;\n\
esac\n";

fn config(dir: &TempDir, qemu_binary: &str, qemu_img: PathBuf) -> RuntimeConfig {
    RuntimeConfig {
        vm_dir: dir.path().join("runs"),
        qemu_binary: qemu_binary.into(),
        qemu_img,
        git_binary: "/usr/bin/git".into(),
        virtiofsd_binary: "/nonexistent/virtiofsd".into(),
        image_max_bytes: 1024 * 1024,
        unsecured: Default::default(),
    }
}

/// A virtiofsd that reports `version`, records its arguments and keeps running like the real one.
fn fake_virtiofsd(dir: &Path, version: &str) -> PathBuf {
    let path = dir.join("virtiofsd");
    let record = dir.join("virtiofsd.args");
    fs::write(
        &path,
        format!(
            "#!/bin/sh\n\
             [ \"$1\" = --version ] && {{ echo 'virtiofsd {version}'; exit 0; }}\n\
             printf '%s\\n' \"$@\" > {record}\n\
             for arg; do case $arg in --socket-path=*) : > \"${{arg#--socket-path=}}\" ;; esac; done\n\
             while :; do sleep 1; done\n",
            record = record.display()
        ),
    )
    .expect("write");
    fs::set_permissions(&path, fs::Permissions::from_mode(0o700)).expect("chmod");
    path
}

fn with_workspace(run: &mut DesiredRun, host: &Path, mode: &str) {
    run.policies.insert(
        "mount".into(),
        Some(json!({
            "workdir": "/naos/alpha",
            "mounts": [{
                "host_path": host.to_str().expect("utf-8"),
                "guest_path": "/naos/alpha",
                "mode": mode,
            }],
        })),
    );
}

fn fake_qemu_img(dir: &TempDir) -> PathBuf {
    let path = dir.path().join("qemu-img");
    fs::write(&path, FAKE_QEMU_IMG).expect("write");
    fs::set_permissions(&path, fs::Permissions::from_mode(0o700)).expect("chmod");
    path
}

fn run_of(bytes: &[u8]) -> DesiredRun {
    let mut run = desired_run("run_a", RunStatus::Starting);
    run.spec.image.digest = digest_of(bytes);
    run
}

// Everything in the VM directory but the image store the runtime keeps beside the VMs.
fn vm_dirs(dir: &TempDir) -> Vec<String> {
    fs::read_dir(dir.path().join("runs"))
        .expect("read dir")
        .map(|entry| {
            entry
                .expect("entry")
                .file_name()
                .to_string_lossy()
                .into_owned()
        })
        .filter(|name| name != IMAGE_DIR && name != BRANCH_DIR)
        .collect()
}

#[tokio::test]
async fn granted_capabilities_are_refused_before_anything_happens() {
    let dir = tempfile::tempdir().expect("tempdir");
    let runtime =
        QemuRuntime::new(&config(&dir, "/bin/false", fake_qemu_img(&dir))).expect("runtime");
    let source = FakeSource::new(IMAGE);
    let mut run = run_of(IMAGE);
    run.policies.insert("beta".into(), Some(json!({})));

    let outcome = runtime.ensure(&run, &source).await;

    assert!(matches!(outcome, Err(AgentError::Runtime(message)) if message.contains("beta")));
    assert_eq!(source.calls(), 0);
    assert!(vm_dirs(&dir).is_empty());
}

#[tokio::test]
async fn malformed_network_policy_is_refused_before_anything_happens() {
    let dir = tempfile::tempdir().expect("tempdir");
    let runtime =
        QemuRuntime::new(&config(&dir, "/bin/false", fake_qemu_img(&dir))).expect("runtime");
    let source = FakeSource::new(IMAGE);
    let mut run = run_of(IMAGE);
    run.policies
        .insert("network".into(), Some(json!({ "allow": "all" })));

    let outcome = runtime.ensure(&run, &source).await;

    assert!(
        matches!(outcome, Err(AgentError::Runtime(message)) if message.contains("invalid network policy"))
    );
    assert_eq!(source.calls(), 0);
    assert!(vm_dirs(&dir).is_empty());
}

#[tokio::test]
async fn malformed_mcp_policy_is_refused_before_anything_happens() {
    let dir = tempfile::tempdir().expect("tempdir");
    let runtime =
        QemuRuntime::new(&config(&dir, "/bin/false", fake_qemu_img(&dir))).expect("runtime");
    let source = FakeSource::new(IMAGE);
    let mut run = run_of(IMAGE);
    run.policies.insert(
        "mcp".into(),
        Some(json!({ "servers": [{ "name": "alpha", "url": "http://example.com/mcp" }] })),
    );

    let outcome = runtime.ensure(&run, &source).await;

    assert!(
        matches!(outcome, Err(AgentError::Runtime(message)) if message.contains("invalid mcp policy"))
    );
    assert_eq!(source.calls(), 0);
    assert!(vm_dirs(&dir).is_empty());
}

#[tokio::test]
async fn malformed_model_policy_is_refused_before_anything_happens() {
    let dir = tempfile::tempdir().expect("tempdir");
    let runtime =
        QemuRuntime::new(&config(&dir, "/bin/false", fake_qemu_img(&dir))).expect("runtime");
    let source = FakeSource::new(IMAGE);
    let mut run = run_of(IMAGE);
    run.policies.insert(
        "model".into(),
        Some(json!({
            "providers": [{
                "name": "alpha", "api": "openai", "url": "http://example.com",
                "credential": "alpha-key", "models": ["alpha-mini"],
                "timeout_seconds": 60, "max_requests_per_minute": 60,
            }],
            "max_input_tokens": 10, "max_output_tokens": 10,
        })),
    );

    let outcome = runtime.ensure(&run, &source).await;

    assert!(
        matches!(outcome, Err(AgentError::Runtime(message)) if message.contains("invalid model policy"))
    );
    assert_eq!(source.calls(), 0);
    assert!(vm_dirs(&dir).is_empty());
}

#[tokio::test]
async fn a_failed_start_leaves_no_gate_behind() {
    let dir = tempfile::tempdir().expect("tempdir");
    let runtime =
        QemuRuntime::new(&config(&dir, "/bin/false", fake_qemu_img(&dir))).expect("runtime");
    let mut run = run_of(IMAGE);
    run.policies.insert(
        "network".into(),
        Some(json!({ "allow": [{ "host": "example.com" }] })),
    );

    assert!(runtime.ensure(&run, &FakeSource::new(IMAGE)).await.is_err());

    assert!(runtime.gates(&run.id).is_none());
}

#[tokio::test]
async fn sync_refreshes_credentials_on_the_kept_gate_and_never_launches() {
    let dir = tempfile::tempdir().expect("tempdir");
    let runtime =
        QemuRuntime::new(&config(&dir, "/bin/false", fake_qemu_img(&dir))).expect("runtime");
    let mut run = desired_run("run_a", RunStatus::Started);
    run.policies.insert(
        "mcp".into(),
        Some(json!({
            "servers": [{
                "name": "alpha", "url": "https://example.com/mcp", "credential": "alpha-token",
                "timeout_seconds": 30, "max_calls_per_minute": 60,
            }],
            "rules": [{"server": "alpha", "tool": "search", "effect": "allow"}],
        })),
    );
    let vm = LocalVm {
        vm_id: "vm_0123456789abcdef0123456789abcdef".into(),
        run_id: run.id.clone(),
        running: true,
    };
    let issue = |run: &mut DesiredRun, value: &str| {
        run.credentials = BTreeMap::from([(
            "alpha-token".to_owned(),
            RunCredential {
                value: value.into(),
                expires_at: u64::MAX,
            },
        )]);
    };

    runtime.sync(&run, &vm).await.expect("sync");
    let first = runtime.gates(&run.id).expect("gates");
    assert_eq!(first.mcp.credential_value("alpha-token"), None);
    issue(&mut run, "alpha-secret-2");
    runtime.sync(&run, &vm).await.expect("sync again");

    let kept = runtime.gates(&run.id).expect("gates");
    assert!(Arc::ptr_eq(&first, &kept));
    assert_eq!(
        kept.mcp.credential_value("alpha-token").as_deref(),
        Some("alpha-secret-2")
    );
    assert!(vm_dirs(&dir).is_empty());
}

#[tokio::test]
async fn sync_swaps_a_changed_shell_policy_on_the_kept_gate() {
    let dir = tempfile::tempdir().expect("tempdir");
    let runtime =
        QemuRuntime::new(&config(&dir, "/bin/false", fake_qemu_img(&dir))).expect("runtime");
    let mut run = desired_run("run_a", RunStatus::Started);
    let vm = LocalVm {
        vm_id: "vm_0123456789abcdef0123456789abcdef".into(),
        run_id: run.id.clone(),
        running: true,
    };
    let grant = |run: &mut DesiredRun, allow: &[&str]| {
        run.policies
            .insert("shell".into(), Some(json!({ "allow": allow })));
    };

    grant(&mut run, &["read_file"]);
    runtime.sync(&run, &vm).await.expect("sync");
    let first = runtime.gates(&run.id).expect("gates");
    grant(&mut run, &["grep", "list_dir"]);
    runtime.sync(&run, &vm).await.expect("sync again");

    let kept = runtime.gates(&run.id).expect("gates");
    assert!(Arc::ptr_eq(&first, &kept));
    assert_eq!(kept.shell.granted(), ["list_dir", "grep"]);
    grant(&mut run, &["rm"]);
    runtime.sync(&run, &vm).await.expect_err("refused");
    assert!(kept.shell.granted().is_empty());
}

#[tokio::test]
async fn sync_swaps_a_changed_network_policy_on_the_kept_gate() {
    let dir = tempfile::tempdir().expect("tempdir");
    let runtime =
        QemuRuntime::new(&config(&dir, "/bin/false", fake_qemu_img(&dir))).expect("runtime");
    let mut run = desired_run("run_a", RunStatus::Started);
    let vm = LocalVm {
        vm_id: "vm_0123456789abcdef0123456789abcdef".into(),
        run_id: run.id.clone(),
        running: true,
    };
    let grant = |run: &mut DesiredRun, document: serde_json::Value| {
        run.policies.insert("network".into(), Some(document));
    };

    grant(&mut run, json!({"deny": [{"host": "example.com"}]}));
    runtime.sync(&run, &vm).await.expect("sync");
    let first = runtime.gates(&run.id).expect("gates");
    assert!(!first.network.allows_any());
    grant(&mut run, json!({"allow": [{"host": "example.com"}]}));
    runtime.sync(&run, &vm).await.expect("sync again");

    let kept = runtime.gates(&run.id).expect("gates");
    assert!(Arc::ptr_eq(&first, &kept));
    assert!(kept.network.allows_any());
    grant(&mut run, json!({"allow": [{"protocol": "ftp"}]}));
    runtime.sync(&run, &vm).await.expect_err("refused");
    assert!(!kept.network.allows_any());
}

fn provider(name: &str, scheme: &str) -> serde_json::Value {
    json!({
        "name": name, "api": "openai", "url": format!("{scheme}://{name}.example.com"),
        "credential": format!("{name}-key"), "models": [format!("{name}-mini")],
        "timeout_seconds": 60, "max_requests_per_minute": 60,
    })
}

#[tokio::test]
async fn sync_swaps_a_changed_model_policy_and_lets_go_of_a_removed_key() {
    let dir = tempfile::tempdir().expect("tempdir");
    let runtime =
        QemuRuntime::new(&config(&dir, "/bin/false", fake_qemu_img(&dir))).expect("runtime");
    let mut run = desired_run("run_a", RunStatus::Started);
    let vm = LocalVm {
        vm_id: "vm_0123456789abcdef0123456789abcdef".into(),
        run_id: run.id.clone(),
        running: true,
    };
    run.credentials = ["alpha-key", "beta-key"]
        .into_iter()
        .map(|name| {
            let credential = RunCredential {
                value: format!("value-{name}"),
                expires_at: u64::MAX,
            };
            (name.to_owned(), credential)
        })
        .collect();
    let grant = |run: &mut DesiredRun, providers: Vec<serde_json::Value>| {
        let document = json!({
            "providers": providers, "max_input_tokens": 10, "max_output_tokens": 10,
        });
        run.policies.insert("model".into(), Some(document));
    };

    grant(
        &mut run,
        vec![provider("alpha", "https"), provider("beta", "https")],
    );
    runtime.sync(&run, &vm).await.expect("sync");
    let first = runtime.gates(&run.id).expect("gates");
    assert!(first.model.holds("beta-key"));
    grant(&mut run, vec![provider("alpha", "https")]);
    runtime.sync(&run, &vm).await.expect("sync again");

    let kept = runtime.gates(&run.id).expect("gates");
    assert!(Arc::ptr_eq(&first, &kept));
    assert_eq!(kept.model.served(), ["alpha-mini"]);
    assert!(kept.model.holds("alpha-key"));
    assert!(!kept.model.holds("beta-key"));
    grant(&mut run, vec![provider("alpha", "http")]);
    runtime.sync(&run, &vm).await.expect_err("refused");
    assert!(kept.model.served().is_empty());
    assert!(!kept.model.holds("alpha-key"));
}

#[tokio::test]
async fn runs_sharing_a_guest_path_read_only_their_own_mounts() {
    let dir = tempfile::tempdir().expect("tempdir");
    let runtime =
        QemuRuntime::new(&config(&dir, "/bin/false", fake_qemu_img(&dir))).expect("runtime");
    let expected = [("run_a", "alpha"), ("run_b", "beta")];
    for (run_id, content) in expected {
        let host = dir.path().join(run_id);
        fs::create_dir(&host).expect("mkdir");
        fs::write(host.join("notes.txt"), content).expect("write");
        let mut run = desired_run(run_id, RunStatus::Started);
        run.policies
            .insert("shell".into(), Some(json!({ "allow": ["read_file"] })));
        run.policies.insert(
            "mount".into(),
            Some(json!({
                "workdir": "/naos/alpha",
                "mounts": [{
                    "host_path": host.to_str().expect("utf-8"),
                    "guest_path": "/naos/alpha",
                    "mode": "rw",
                }],
            })),
        );
        let vm = LocalVm {
            vm_id: format!("vm_{}", random_hex(16).expect("id")),
            run_id: run_id.into(),
            running: true,
        };
        runtime.sync(&run, &vm).await.expect("sync");
    }

    for (run_id, content) in expected {
        let gates = runtime.gates(run_id).expect("gates");
        let read = gates
            .shell
            .call(ShellRequest::ReadFile {
                path: "/naos/alpha/notes.txt".into(),
            })
            .await
            .expect("read");
        let ShellResponse::File(bytes) = read else {
            panic!("file");
        };
        assert_eq!(bytes, content.as_bytes(), "{run_id}");
    }
}

#[tokio::test]
async fn malformed_mount_policy_is_refused_before_anything_happens() {
    let dir = tempfile::tempdir().expect("tempdir");
    let runtime =
        QemuRuntime::new(&config(&dir, "/bin/false", fake_qemu_img(&dir))).expect("runtime");
    let source = FakeSource::new(IMAGE);
    let mut run = run_of(IMAGE);
    run.policies
        .insert("mount".into(), Some(json!({ "workdir": "/naos/alpha" })));

    let outcome = runtime.ensure(&run, &source).await;

    assert!(
        matches!(outcome, Err(AgentError::Runtime(message)) if message.contains("invalid mount policy"))
    );
    assert_eq!(source.calls(), 0);
    assert!(vm_dirs(&dir).is_empty());
}

#[tokio::test]
async fn failed_qemu_start_leaves_no_vm_behind() {
    let dir = tempfile::tempdir().expect("tempdir");
    let runtime =
        QemuRuntime::new(&config(&dir, "/bin/false", fake_qemu_img(&dir))).expect("runtime");

    let outcome = runtime
        .ensure(&run_of(IMAGE), &FakeSource::new(IMAGE))
        .await;

    assert!(
        matches!(outcome, Err(AgentError::Runtime(message)) if message.contains("qemu exited"))
    );
    assert!(vm_dirs(&dir).is_empty());
    assert!(runtime.list().await.expect("list").is_empty());
}

#[tokio::test]
async fn a_workspace_is_shared_read_only_and_released_when_qemu_fails() {
    let dir = tempfile::tempdir().expect("tempdir");
    let bin = tempfile::tempdir().expect("tempdir");
    let workspace = dir.path().join("alpha");
    fs::create_dir(&workspace).expect("mkdir");
    let mut config = config(&dir, "/bin/false", fake_qemu_img(&dir));
    config.virtiofsd_binary = fake_virtiofsd(bin.path(), "1.13.0");
    let runtime = QemuRuntime::new(&config).expect("runtime");
    let mut run = run_of(IMAGE);
    with_workspace(&mut run, &workspace, "rw");

    let outcome = runtime.ensure(&run, &FakeSource::new(IMAGE)).await;

    assert!(
        matches!(outcome, Err(AgentError::Runtime(message)) if message.contains("qemu exited"))
    );
    let recorded = fs::read_to_string(bin.path().join("virtiofsd.args")).expect("args");
    let args: Vec<&str> = recorded.lines().collect();
    for expected in ["--readonly", "--sandbox=namespace", "--cache=never"] {
        assert!(args.contains(&expected), "{expected} in {args:?}");
    }
    assert!(args.contains(&format!("--shared-dir={}", workspace.display()).as_str()));
    let socket = args
        .iter()
        .find_map(|arg| arg.strip_prefix("--socket-path="))
        .expect("socket");
    let paths = VmPaths::new(Path::new(socket).parent().expect("vm dir").to_path_buf());
    assert!(
        share_pids(&paths).is_empty(),
        "virtiofsd outlived the failed start"
    );
    assert!(vm_dirs(&dir).is_empty());
}

#[tokio::test]
async fn a_workspace_needs_a_virtiofsd_that_can_refuse_writes() {
    let dir = tempfile::tempdir().expect("tempdir");
    let bin = tempfile::tempdir().expect("tempdir");
    let workspace = dir.path().join("alpha");
    fs::create_dir(&workspace).expect("mkdir");
    let mut config = config(&dir, "/bin/false", fake_qemu_img(&dir));
    config.virtiofsd_binary = fake_virtiofsd(bin.path(), "1.10.0");
    let runtime = QemuRuntime::new(&config).expect("runtime");
    let source = FakeSource::new(IMAGE);
    let mut run = run_of(IMAGE);
    with_workspace(&mut run, &workspace, "rw");

    let outcome = runtime.ensure(&run, &source).await;

    assert!(
        matches!(outcome, Err(AgentError::Runtime(message)) if message.contains("virtiofsd 1.13"))
    );
    assert_eq!(source.calls(), 0);
    assert!(vm_dirs(&dir).is_empty());
    assert!(!bin.path().join("virtiofsd.args").exists());
}

#[tokio::test]
async fn a_workspace_reached_through_a_symlink_is_refused() {
    let dir = tempfile::tempdir().expect("tempdir");
    let bin = tempfile::tempdir().expect("tempdir");
    let target = dir.path().join("beta");
    fs::create_dir(&target).expect("mkdir");
    let link = dir.path().join("alpha");
    std::os::unix::fs::symlink(&target, &link).expect("symlink");
    let mut config = config(&dir, "/bin/false", fake_qemu_img(&dir));
    config.virtiofsd_binary = fake_virtiofsd(bin.path(), "1.13.0");
    let runtime = QemuRuntime::new(&config).expect("runtime");
    let source = FakeSource::new(IMAGE);
    let mut run = run_of(IMAGE);
    with_workspace(&mut run, &link, "rw");

    let outcome = runtime.ensure(&run, &source).await;

    assert!(
        matches!(outcome, Err(AgentError::Runtime(message) | AgentError::Config(message)) if message.contains("symlink"))
    );
    assert_eq!(source.calls(), 0);
    assert!(vm_dirs(&dir).is_empty());
}

#[tokio::test]
async fn a_planted_image_never_boots() {
    let dir = tempfile::tempdir().expect("tempdir");
    let runtime =
        QemuRuntime::new(&config(&dir, "/bin/false", fake_qemu_img(&dir))).expect("runtime");
    let run = run_of(IMAGE);
    let cached = runtime.images.path(&run.spec.image.digest).expect("path");
    fs::write(&cached, b"qcow2-beta").expect("plant");
    fs::set_permissions(&cached, fs::Permissions::from_mode(0o444)).expect("chmod");
    let source = FakeSource::new(IMAGE);

    let _ = runtime.ensure(&run, &source).await;

    assert_eq!(source.calls(), 1);
    assert_eq!(fs::read(&cached).expect("read"), IMAGE);
}

#[test]
fn a_new_runtime_keeps_no_image_of_a_former_one() {
    let dir = tempfile::tempdir().expect("tempdir");
    let settings = config(&dir, "/bin/false", fake_qemu_img(&dir));
    let former = QemuRuntime::new(&settings).expect("runtime");
    let left = former
        .images
        .path(&run_of(IMAGE).spec.image.digest)
        .expect("path");
    fs::write(&left, IMAGE).expect("plant");

    QemuRuntime::new(&settings).expect("runtime");

    assert!(!left.exists());
}

#[tokio::test]
async fn list_reports_dead_vms_and_destroy_is_idempotent() {
    let dir = tempfile::tempdir().expect("tempdir");
    let runtime =
        QemuRuntime::new(&config(&dir, "/bin/false", fake_qemu_img(&dir))).expect("runtime");
    let vm_id = "vm_0123456789abcdef0123456789abcdef";
    let vm_dir = dir.path().join("runs").join(vm_id);
    fs::create_dir(&vm_dir).expect("mkdir");
    fs::write(
        vm_dir.join("vm.json"),
        json!({ "vm_id": vm_id, "run_id": "run_a", "image_id": "image_alpha", "digest": digest_of(IMAGE) })
            .to_string(),
    )
    .expect("meta");
    fs::create_dir(dir.path().join("runs").join("junk")).expect("mkdir");

    let vms = runtime.list().await.expect("list");

    let dead = LocalVm {
        vm_id: vm_id.into(),
        run_id: "run_a".into(),
        running: false,
    };
    assert_eq!(vms, vec![dead.clone()]);
    runtime.destroy(&dead).await.expect("destroy");
    runtime.destroy(&dead).await.expect("destroy again");
    assert_eq!(vm_dirs(&dir), vec!["junk".to_owned()]);
}

fn stopped_vm(dir: &TempDir) -> (LocalVm, PathBuf) {
    let vm = LocalVm {
        vm_id: "vm_0123456789abcdef0123456789abcdef".into(),
        run_id: "run_a".into(),
        running: false,
    };
    let vm_dir = dir.path().join("runs").join(&vm.vm_id);
    fs::create_dir(&vm_dir).expect("mkdir");
    (vm, vm_dir)
}

#[tokio::test]
async fn a_run_without_a_writable_workspace_collects_an_empty_diff_once() {
    let dir = tempfile::tempdir().expect("tempdir");
    let runtime =
        QemuRuntime::new(&config(&dir, "/bin/false", fake_qemu_img(&dir))).expect("runtime");
    let (vm, vm_dir) = stopped_vm(&dir);
    let host = dir.path().join("alpha");
    fs::create_dir(&host).expect("workspace");
    let mut run = desired_run("run_a", RunStatus::Collecting);
    with_workspace(&mut run, &host, "ro");

    runtime.collect(&run, &vm).await.expect("collect");
    assert_eq!(
        fs::read_to_string(vm_dir.join("diff.json")).expect("diff"),
        r#"{"entries":[]}"#
    );
    assert_eq!(
        fs::metadata(vm_dir.join("diff.json"))
            .expect("meta")
            .permissions()
            .mode()
            & 0o777,
        0o600
    );

    let kept = r#"{"entries":[{"path":"kept","change":"created","kind":"dir"}]}"#;
    fs::write(vm_dir.join("diff.json"), kept).expect("write");
    let again = runtime.collect(&run, &vm).await.expect("collect again");
    assert_eq!(again.entries[0].path, "kept");
    assert_eq!(
        fs::read_to_string(vm_dir.join("diff.json")).expect("diff"),
        kept
    );
}

#[tokio::test]
async fn a_writable_workspace_is_collected_from_its_upper_disk() {
    let dir = tempfile::tempdir().expect("tempdir");
    let runtime =
        QemuRuntime::new(&config(&dir, "/bin/false", fake_qemu_img(&dir))).expect("runtime");
    let (vm, vm_dir) = stopped_vm(&dir);
    let host = dir.path().join("alpha");
    fs::create_dir(&host).expect("workspace");
    fs::write(host.join("old.txt"), "old\n").expect("write");
    let mut run = desired_run("run_a", RunStatus::Collecting);
    with_workspace(&mut run, &host, "rw");
    let upper = ext4_image(
        &vm_dir,
        "upper.img",
        "mkdir data\nmkdir work\ncd data\nmknod old.txt c 0 0\n",
    );
    fs::remove_file(vm_dir.join("upper.img.debugfs")).expect("script");

    runtime.collect(&run, &vm).await.expect("collect");

    let diff: Value =
        serde_json::from_slice(&fs::read(vm_dir.join("diff.json")).expect("diff")).expect("json");
    assert_eq!(diff["entries"][0]["path"], "old.txt");
    assert_eq!(diff["entries"][0]["change"], "deleted");
    assert!(upper.exists());
    assert_eq!(
        fs::read_to_string(host.join("old.txt")).expect("host"),
        "old\n"
    );
}

#[tokio::test]
async fn a_broken_upper_disk_leaves_no_diff() {
    let dir = tempfile::tempdir().expect("tempdir");
    let runtime =
        QemuRuntime::new(&config(&dir, "/bin/false", fake_qemu_img(&dir))).expect("runtime");
    let (vm, vm_dir) = stopped_vm(&dir);
    let host = dir.path().join("alpha");
    fs::create_dir(&host).expect("workspace");
    let mut run = desired_run("run_a", RunStatus::Collecting);
    with_workspace(&mut run, &host, "rw");
    fs::write(vm_dir.join("upper.img"), vec![0u8; 1 << 20]).expect("upper");

    assert!(runtime.collect(&run, &vm).await.is_err());
    assert!(!vm_dir.join("diff.json").exists());
}

#[tokio::test]
async fn destroying_a_vm_with_changes_archives_them() {
    let dir = tempfile::tempdir().expect("tempdir");
    let runtime =
        QemuRuntime::new(&config(&dir, "/bin/false", fake_qemu_img(&dir))).expect("runtime");
    let (vm, vm_dir) = stopped_vm(&dir);
    for kept in ["upper.img", "diff.json", "overlay.qcow2"] {
        fs::write(vm_dir.join(kept), kept).expect("write");
    }
    fs::create_dir(vm_dir.join("merge")).expect("merge");

    runtime.destroy(&vm).await.expect("destroy");

    let archived = dir.path().join("runs").join("archive").join(&vm.vm_id);
    assert_eq!(vm_dirs(&dir), vec!["archive".to_owned()]);
    assert!(archived.join("upper.img").exists() && archived.join("diff.json").exists());
    assert!(archived.join("merge").is_dir());
    assert!(!archived.join("overlay.qcow2").exists());
    assert!(runtime.list().await.expect("list").is_empty());
}

#[tokio::test]
async fn a_run_without_a_writable_workspace_merges_nothing() {
    let dir = tempfile::tempdir().expect("tempdir");
    let runtime =
        QemuRuntime::new(&config(&dir, "/bin/false", fake_qemu_img(&dir))).expect("runtime");
    let (vm, vm_dir) = stopped_vm(&dir);
    let run = desired_run("run_a", RunStatus::WaitingMerge);
    runtime.collect(&run, &vm).await.expect("collect");

    let outcome = runtime
        .merge(&run, &vm, &Decision::default())
        .await
        .expect("merge");

    assert_eq!(outcome, Outcome::Applied(Default::default()));
    assert!(vm_dir.join("merge").join("result.json").exists());
    let foreign = Decision {
        paths: vec!["notes.txt".into()],
        ..Decision::default()
    };
    fs::remove_file(vm_dir.join("merge").join("result.json")).expect("reset");
    assert!(matches!(
        runtime.merge(&run, &vm, &foreign).await.expect("merge"),
        Outcome::Conflict { .. }
    ));
}

#[tokio::test]
async fn unsafe_vm_ids_are_refused() {
    let dir = tempfile::tempdir().expect("tempdir");
    let runtime =
        QemuRuntime::new(&config(&dir, "/bin/false", fake_qemu_img(&dir))).expect("runtime");
    let forged = LocalVm {
        vm_id: "images".into(),
        run_id: "run_a".into(),
        running: false,
    };

    assert!(runtime.destroy(&forged).await.is_err());
    assert!(runtime.stop(&forged).await.is_err());
    assert!(dir.path().join("runs/images").exists());
}

#[tokio::test]
#[ignore = "boots a real VM: NAOS_TEST_IMAGE=<qcow2> cargo test -p naos-runner -- --ignored"]
async fn real_image_boots_probes_and_is_cleaned_up() {
    let image = std::env::var("NAOS_TEST_IMAGE").expect("NAOS_TEST_IMAGE names a built image");
    let bytes = fs::read(&image).expect("read image");
    let dir = tempfile::tempdir().expect("tempdir");
    let mut config = config(
        &dir,
        crate::libs::config::DEFAULT_QEMU_BINARY,
        crate::libs::config::DEFAULT_QEMU_IMG.into(),
    );
    config.image_max_bytes = u64::MAX;
    config.virtiofsd_binary = crate::libs::config::DEFAULT_VIRTIOFSD_BINARY.into();
    let runtime = QemuRuntime::new(&config).expect("runtime");
    let source = FakeSource::new(bytes.clone());
    let mut first = run_of(&bytes);
    first.spec.runtime.disk_gib = 8;
    first.spec.runtime.memory_mib = 2048;
    let mut second = first.clone();
    second.id = "run_b".into();
    let workspace = dir.path().join("alpha");
    fs::create_dir(&workspace).expect("mkdir");
    fs::write(workspace.join("notes.txt"), "alpha\n").expect("write");
    with_workspace(&mut first, &workspace, "rw");

    let alpha = runtime.ensure(&first, &source).await.expect("boot run_a");
    let beta = runtime.ensure(&second, &source).await.expect("boot run_b");
    let again = runtime.ensure(&first, &source).await.expect("reuse run_a");

    assert_eq!(again.vm_id, alpha.vm_id);
    assert_ne!(alpha.vm_id, beta.vm_id);
    assert_eq!(source.calls(), 1);
    let boot_log = runtime.paths(&alpha.vm_id).expect("paths").boot_log();
    let deadline = Instant::now() + Duration::from_secs(180);
    loop {
        let log = fs::read_to_string(&boot_log).unwrap_or_default();
        assert!(!log.contains("naos-probe fail"), "{log}");
        if log.contains("naos-ready") && log.contains("naos-probe ok") {
            break;
        }
        assert!(
            Instant::now() < deadline,
            "guest did not report its probes:\n{log}"
        );
        tokio::time::sleep(Duration::from_secs(1)).await;
    }

    let cmdline = |vm: &LocalVm| {
        let pid = find_pid(&vm.vm_id).expect("running");
        let raw = fs::read(format!("/proc/{pid}/cmdline")).expect("cmdline");
        String::from_utf8_lossy(&raw).into_owned()
    };
    for (own, other) in [(&alpha, &beta), (&beta, &alpha)] {
        let other_dir = runtime.paths(&other.vm_id).expect("paths").dir;
        assert!(
            !cmdline(own).contains(other_dir.to_str().expect("utf-8")),
            "{} reaches the directory of {}",
            own.vm_id,
            other.vm_id
        );
    }

    let pid = find_pid(&beta.vm_id).expect("run_b is running");
    kill(Pid::from_raw(pid), Signal::SIGKILL).expect("kill run_b");
    assert!(wait_gone(&beta.vm_id, KILL_TIMEOUT).await);
    let listed = runtime.list().await.expect("list");
    assert!(listed
        .iter()
        .any(|vm| vm.vm_id == beta.vm_id && !vm.running));

    for vm in &listed {
        runtime.destroy(vm).await.expect("destroy");
    }
    assert!(runtime.list().await.expect("list").is_empty());
    let base = runtime.images.path(&first.spec.image.digest).expect("path");
    assert_eq!(
        digest_of(&fs::read(base).expect("base")),
        first.spec.image.digest,
        "base image is untouched by the guest"
    );
    let entries: Vec<_> = fs::read_dir(&workspace)
        .expect("workspace")
        .map(|entry| entry.expect("entry").file_name())
        .collect();
    assert_eq!(entries, vec![std::ffi::OsString::from("notes.txt")]);
    assert_eq!(
        fs::read_to_string(workspace.join("notes.txt")).expect("notes"),
        "alpha\n",
        "the guest wrote through the read-only share"
    );
}

const GRANTED: &str = "agent-key";

/// A started Run that grants one secret to its agent, with the value the API issued for it.
fn secret_run(run_id: &str, value: &str) -> (DesiredRun, LocalVm) {
    let mut run = desired_run(run_id, RunStatus::Started);
    run.policies.insert(
        "mcp".into(),
        Some(json!({
            "servers": [],
            "secrets": [GRANTED],
            "rules": [{
                "server": "secrets", "tool": "get", "effect": "allow",
                "arguments": {"name": {"equals": GRANTED}},
            }],
        })),
    );
    run.secrets = BTreeMap::from([(
        GRANTED.to_owned(),
        RunCredential {
            value: value.into(),
            expires_at: u64::MAX,
        },
    )]);
    let vm = LocalVm {
        vm_id: format!("vm_{}", random_hex(16).expect("id")),
        run_id: run_id.into(),
        running: true,
    };
    (run, vm)
}

fn secret_of(runtime: &QemuRuntime, run_id: &str) -> Option<String> {
    let gates = runtime.gates(run_id)?;
    let policy = gates.mcp.policy();
    gates.mcp.secret(&policy, GRANTED)
}

fn files_holding(dir: &Path, needle: &[u8]) -> Vec<PathBuf> {
    let mut found = Vec::new();
    for entry in fs::read_dir(dir).expect("read dir") {
        let path = entry.expect("entry").path();
        if path.is_dir() {
            found.extend(files_holding(&path, needle));
        } else if fs::read(&path)
            .expect("read")
            .windows(needle.len())
            .any(|window| window == needle)
        {
            found.push(path);
        }
    }
    found
}

#[tokio::test]
async fn a_run_that_stops_lets_go_of_its_secrets_and_the_other_keeps_its_own() {
    let dir = tempfile::tempdir().expect("tempdir");
    let runtime =
        QemuRuntime::new(&config(&dir, "/bin/false", fake_qemu_img(&dir))).expect("runtime");
    let (alpha, alpha_vm) = secret_run("run_a", "value-alpha");
    let (beta, beta_vm) = secret_run("run_b", "value-beta");
    runtime.sync(&alpha, &alpha_vm).await.expect("sync");
    runtime.sync(&beta, &beta_vm).await.expect("sync");
    assert_eq!(secret_of(&runtime, "run_a").as_deref(), Some("value-alpha"));
    let held = runtime.gates("run_a").expect("gates");

    runtime.stop(&alpha_vm).await.expect("stop");

    assert!(runtime.gates("run_a").is_none());
    assert!(held.mcp.secret_names().is_empty());
    assert_eq!(secret_of(&runtime, "run_b").as_deref(), Some("value-beta"));
}

#[tokio::test]
async fn collecting_a_run_lets_go_of_its_secrets() {
    let dir = tempfile::tempdir().expect("tempdir");
    let runtime =
        QemuRuntime::new(&config(&dir, "/bin/false", fake_qemu_img(&dir))).expect("runtime");
    let (run, vm) = secret_run("run_a", "value-alpha");
    runtime.sync(&run, &vm).await.expect("sync");

    let _ = runtime.collect(&run, &vm).await;

    assert!(runtime.gates("run_a").is_none());
}

#[tokio::test]
async fn a_start_that_fails_before_a_vm_exists_leaves_no_gate_behind() {
    let dir = tempfile::tempdir().expect("tempdir");
    let runtime =
        QemuRuntime::new(&config(&dir, "/bin/false", fake_qemu_img(&dir))).expect("runtime");
    let (mut run, _) = secret_run("run_a", "value-alpha");
    run.status = RunStatus::Starting;
    let oversized = FakeSource::new(vec![0_u8; 2 * 1024 * 1024]);

    assert!(runtime.ensure(&run, &oversized).await.is_err());

    assert!(runtime.gates("run_a").is_none());
    assert!(vm_dirs(&dir).is_empty());
}

#[tokio::test]
async fn a_vm_that_cannot_be_destroyed_is_left_without_its_gates() {
    let dir = tempfile::tempdir().expect("tempdir");
    let runtime =
        QemuRuntime::new(&config(&dir, "/bin/false", fake_qemu_img(&dir))).expect("runtime");
    let (run, mut vm) = secret_run("run_a", "value-alpha");
    runtime.sync(&run, &vm).await.expect("sync");
    vm.vm_id = "../alpha".into();

    assert!(runtime.destroy(&vm).await.is_err());

    assert!(runtime.gates("run_a").is_none());
}

#[tokio::test]
async fn a_revoked_runtime_holds_no_run() {
    let dir = tempfile::tempdir().expect("tempdir");
    let runtime =
        QemuRuntime::new(&config(&dir, "/bin/false", fake_qemu_img(&dir))).expect("runtime");
    let (alpha, alpha_vm) = secret_run("run_a", "value-alpha");
    let (beta, beta_vm) = secret_run("run_b", "value-beta");
    runtime.sync(&alpha, &alpha_vm).await.expect("sync");
    runtime.sync(&beta, &beta_vm).await.expect("sync");
    let held = runtime.gates("run_b").expect("gates");

    runtime.revoke();

    assert!(runtime.gates("run_a").is_none());
    assert!(runtime.gates("run_b").is_none());
    assert!(held.mcp.secret_names().is_empty());
}

#[tokio::test]
async fn a_restarted_runner_holds_nothing_until_the_api_names_the_run() {
    let dir = tempfile::tempdir().expect("tempdir");
    let settings = config(&dir, "/bin/false", fake_qemu_img(&dir));
    let (run, vm) = secret_run("run_a", "value-alpha");
    let before = QemuRuntime::new(&settings).expect("runtime");
    before.sync(&run, &vm).await.expect("sync");
    drop(before);

    let restarted = QemuRuntime::new(&settings).expect("runtime");

    assert!(restarted.gates("run_a").is_none());
    assert!(files_holding(dir.path(), b"value-alpha").is_empty());
    restarted.sync(&run, &vm).await.expect("sync");
    assert_eq!(
        secret_of(&restarted, "run_a").as_deref(),
        Some("value-alpha")
    );
    assert!(secret_of(&restarted, "run_b").is_none());
}

#[test]
fn collected_changes_are_found_in_the_vm_directory_or_the_archive() {
    let dir = tempfile::tempdir().expect("tempdir");
    let place = |at: PathBuf, run_id: &str, workspace: Option<&str>| {
        fs::create_dir_all(&at).expect("mkdir");
        let vm_id = at.file_name().and_then(OsStr::to_str).expect("name");
        let meta = json!({"vm_id": vm_id, "run_id": run_id, "image_id": "img_a",
            "digest": "sha256:a", "workspace": workspace});
        fs::write(at.join("vm.json"), meta.to_string()).expect("meta");
        fs::write(at.join("diff.json"), r#"{"entries": []}"#).expect("diff");
    };
    let (live, kept) = (
        format!("vm_{}", "a".repeat(32)),
        format!("vm_{}", "b".repeat(32)),
    );
    place(dir.path().join(&live), "run_alpha", Some("/srv/alpha"));
    place(dir.path().join(ARCHIVE_DIR).join(&kept), "run_beta", None);

    let alpha = changes_of(dir.path(), "run_alpha").expect("alpha");
    let beta = changes_of(dir.path(), "run_beta").expect("beta");

    assert_eq!(alpha.0.dir, dir.path().join(&live));
    assert_eq!(alpha.1, Some(PathBuf::from("/srv/alpha")));
    assert_eq!(beta.0.dir, dir.path().join(ARCHIVE_DIR).join(&kept));
    assert_eq!(beta.1, None);
    assert!(changes_of(dir.path(), "run_gamma").is_none());
}

#[test]
fn a_base_image_naming_a_host_file_is_refused() {
    let plain = json!({"virtual-size": 4096, "format-specific": {"type": "qcow2", "data": {}}});
    let backed = json!({"virtual-size": 4096, "backing-filename": "/etc/shadow"});
    let external = json!({
        "virtual-size": 4096,
        "format-specific": {"type": "qcow2", "data": {"data-file": "/etc/shadow"}},
    });

    assert_eq!(base_size(&plain).expect("size"), 4096);
    assert!(base_size(&backed).is_err());
    assert!(base_size(&external).is_err());
}

#[tokio::test]
async fn a_policy_the_runner_cannot_enforce_drops_the_kept_mcp_grants() {
    let dir = tempfile::tempdir().expect("tempdir");
    let runtime =
        QemuRuntime::new(&config(&dir, "/bin/false", fake_qemu_img(&dir))).expect("runtime");
    let (mut run, vm) = secret_run("run_a", "value-alpha");
    runtime.sync(&run, &vm).await.expect("sync");
    assert_eq!(secret_of(&runtime, "run_a").as_deref(), Some("value-alpha"));
    let held = runtime.gates("run_a").expect("gates");

    run.policies.insert("printer".into(), Some(json!({})));
    assert!(runtime.sync(&run, &vm).await.is_err());

    assert_eq!(secret_of(&runtime, "run_a"), None);
    assert!(held.mcp.secret_names().is_empty());
}

/// A stand-in for this binary's helper: records its arguments and opens the socket QEMU waits for.
fn fake_mount(dir: &Path) -> PathBuf {
    let path = dir.join("mount");
    let record = dir.join("mount.args");
    let script = format!(
        "#!/bin/sh\nprintf '%s\\n' \"$@\" > {0}.tmp\nenv >> {0}.env\nmv {0}.tmp {0}\n: > \"$2\"\nsleep 60 &\nwait\n",
        record.display()
    );
    fs::write(&path, script).expect("script");
    fs::set_permissions(&path, fs::Permissions::from_mode(0o755)).expect("chmod");
    path
}

fn with_secrets(run: &mut DesiredRun, mounts: &[(&str, &str)], granted: &[&str]) {
    let rules: Vec<Value> = granted
        .iter()
        .map(|name| {
            json!({
                "server": "secrets", "tool": "get", "effect": "allow",
                "arguments": {"name": {"equals": name}},
            })
        })
        .collect();
    let document = json!({"servers": [], "secrets": granted, "rules": rules});
    run.policies.insert("mcp".into(), Some(document));
    for (name, path) in mounts {
        run.mounts.insert((*name).into(), (*path).into());
        let value = format!("canary-{name}");
        let expires_at = u64::MAX;
        run.secrets
            .insert((*name).into(), RunCredential { value, expires_at });
    }
}

#[tokio::test]
async fn only_granted_secrets_are_mounted_and_a_failed_start_ends_the_helper() {
    let dir = tempfile::tempdir().expect("tempdir");
    let bin = tempfile::tempdir().expect("tempdir");
    let config = config(&dir, "/bin/false", fake_qemu_img(&dir));
    let mut runtime = QemuRuntime::new(&config).expect("runtime");
    runtime.own_binary = fake_mount(bin.path());
    let mut run = run_of(IMAGE);
    let mounts = [
        ("alpha", "/run/secrets/alpha"),
        ("beta", "/home/naos/.beta/b.json"),
        ("other", "/run/secrets/other"),
    ];
    with_secrets(&mut run, &mounts, &["alpha", "beta"]);

    let outcome = runtime.ensure(&run, &FakeSource::new(IMAGE)).await;

    assert!(
        matches!(&outcome, Err(AgentError::Runtime(message)) if message.contains("qemu exited")),
        "{outcome:?}"
    );
    let recorded = fs::read_to_string(bin.path().join("mount.args")).expect("args");
    let args: Vec<&str> = recorded.lines().collect();
    assert_eq!(args[0], secrets::COMMAND);
    assert!(args[1].ends_with("/secrets.sock") && args[2].ends_with("/values.sock"));
    assert_eq!(args[3..], ["alpha", "beta"]);
    let env = fs::read_to_string(bin.path().join("mount.args.env")).expect("env");
    assert!(!recorded.contains("canary") && !env.contains("canary") && !env.contains("NAOS_"));
    // Not through share_pids, which is what has to find it.
    let socket = args[1].as_bytes().to_vec();
    let left = own_processes()
        .into_iter()
        .filter(|(_, args)| args.contains(&socket));
    assert_eq!(left.count(), 0, "the helper outlived the start");
    assert!(vm_dirs(&dir).is_empty());
    assert!(runtime.mount_links.lock().expect("links").is_empty());
}

#[tokio::test]
async fn a_run_whose_mounts_collide_fails_before_the_image_is_fetched() {
    let dir = tempfile::tempdir().expect("tempdir");
    let config = config(&dir, "/bin/false", fake_qemu_img(&dir));
    let runtime = QemuRuntime::new(&config).expect("runtime");
    let source = FakeSource::new(IMAGE);
    for other in ["/run/secrets/a", "/run/secrets/a/b", "/etc/passwd"] {
        let mut run = run_of(IMAGE);
        let mounts = [("alpha", "/run/secrets/a"), ("beta", other)];
        with_secrets(&mut run, &mounts, &["alpha", "beta"]);
        assert!(runtime.ensure(&run, &source).await.is_err(), "{other}");
    }
    assert_eq!(source.calls(), 0);
    assert!(vm_dirs(&dir).is_empty());
}

#[tokio::test]
async fn the_mount_follows_the_run_and_ends_with_it() {
    let dir = tempfile::tempdir().expect("tempdir");
    let config = config(&dir, "/bin/false", fake_qemu_img(&dir));
    let runtime = QemuRuntime::new(&config).expect("runtime");
    let (values, held) = watch::channel(link::Values::new());
    let names = || held.borrow().keys().cloned().collect::<Vec<_>>();
    let mut run = run_of(IMAGE);
    let mounts = [
        ("alpha", "/run/secrets/alpha"),
        ("beta", "/run/secrets/beta"),
    ];
    with_secrets(&mut run, &mounts, &["alpha", "beta"]);
    let task = tokio::spawn(std::future::pending::<()>());
    let link = MountLink {
        mounts: run.mounts.clone(),
        values,
        task: task.abort_handle(),
    };
    runtime
        .mount_links
        .lock()
        .expect("links")
        .insert(run.id.clone(), link);

    runtime.register(&run).expect("register");
    assert_eq!(names(), ["alpha", "beta"]);
    assert_eq!(held.borrow()["alpha"].value, "canary-alpha");

    let mut moved = run.clone();
    moved
        .mounts
        .insert("alpha".into(), "/run/secrets/moved".into());
    runtime.register(&moved).expect("moved");
    assert_eq!(names(), ["beta"]);

    let mut unmounted = run.clone();
    unmounted.mounts.clear();
    runtime.register(&unmounted).expect("unmounted");
    assert!(names().is_empty());

    let mut narrowed = run.clone();
    with_secrets(&mut narrowed, &[], &["beta"]);
    runtime.register(&narrowed).expect("narrowed");
    assert_eq!(names(), ["beta"]);

    runtime.register(&run).expect("again");
    assert_eq!(names(), ["alpha", "beta"]);
    let mut broken = run.clone();
    broken
        .policies
        .insert("mcp".into(), Some(json!({"rules": 1})));
    assert!(runtime.register(&broken).is_err());
    assert!(names().is_empty(), "a refused policy kept its values");

    runtime.revoke();
    assert!(runtime.mount_links.lock().expect("links").is_empty());
    let ended = tokio::time::timeout(Duration::from_secs(5), task).await;
    let ended = ended.expect("the connection outlived the Run");
    assert!(ended.expect_err("aborted").is_cancelled());
}

/// A qemu that keeps the session it was handed, then fails like a broken one.
fn keeps_session(dir: &Path) -> PathBuf {
    let path = dir.join("qemu");
    let script = format!(
        "#!/bin/sh\ncp session.json {}\nexit 1\n",
        dir.join("session.kept").display()
    );
    fs::write(&path, script).expect("script");
    fs::set_permissions(&path, fs::Permissions::from_mode(0o755)).expect("chmod");
    path
}

/// What the VM of `run` is told when it starts.
async fn session_of(run: &DesiredRun) -> Value {
    let dir = tempfile::tempdir().expect("tempdir");
    let bin = tempfile::tempdir().expect("tempdir");
    let qemu = keeps_session(bin.path());
    let config = config(&dir, qemu.to_str().expect("path"), fake_qemu_img(&dir));
    let runtime = QemuRuntime::new(&config).expect("runtime");

    let outcome = runtime.ensure(run, &FakeSource::new(IMAGE)).await;

    assert!(outcome.is_err());
    let kept = fs::read(bin.path().join("session.kept")).expect("session");
    serde_json::from_slice(&kept).expect("json")
}

#[tokio::test]
async fn the_vm_is_told_the_harness_of_the_run() {
    for (sent, told) in [
        (None, "goose"),
        (Some("goose"), "goose"),
        (Some("claude"), "claude"),
        (Some("gemini"), "gemini"),
        (Some("opencode"), "opencode"),
        (Some("pi"), "pi"),
        (Some("codex"), "codex"),
        (Some("kimi"), "kimi"),
    ] {
        let mut spec = json!({
            "image": {"id": "image_alpha", "digest": digest_of(IMAGE)},
            "runtime": {"cpu": 1, "memory_mib": 512, "disk_gib": 1},
        });
        if let Some(harness) = sent {
            spec["harness"] = json!(harness);
        }
        let mut run = run_of(IMAGE);
        run.spec = serde_json::from_value(spec).expect("spec");

        let session = session_of(&run).await;
        assert_eq!(session["agent"], told, "{sent:?}");
        assert_eq!(session["models"], json!([]));
    }
}

#[test]
fn the_models_keep_the_order_of_the_policy() {
    let mut run = run_of(IMAGE);
    let policy = json!({"providers": [
        {"api": "anthropic", "models": ["beta/max@1:x", "beta-mini"]},
        {"api": "gemini", "models": ["gamma"]},
        {"api": "openai", "models": ["alpha"]},
    ]});
    run.policies.insert("model".into(), Some(policy));
    // The gateway also serves a gemini model in Google's own API, which Gemini CLI speaks.
    assert_eq!(
        models_of(&run),
        [
            json!({"api": "anthropic", "name": "beta/max@1:x"}),
            json!({"api": "anthropic", "name": "beta-mini"}),
            json!({"api": "openai", "name": "gamma", "gemini": true}),
            json!({"api": "openai", "name": "alpha"}),
        ]
    );

    for policy in [None, Some(json!({})), Some(json!({"providers": 1}))] {
        run.policies.insert("model".into(), policy);
        assert!(models_of(&run).is_empty());
    }
}

#[test]
fn the_start_model_of_the_agent_goes_first() {
    let mut run = run_of(IMAGE);
    let policy = json!({"providers": [
        {"api": "anthropic", "models": ["beta-max", "beta-mini"]},
        {"api": "openai", "models": ["alpha", "alpha-mini"]},
    ], "start": {"codex": "alpha-mini", "goose": "beta-mini", "pi": "gamma"}});
    run.policies.insert("model".into(), Some(policy));
    let names = |run: &DesiredRun| -> Vec<Value> {
        models_of(run)
            .iter()
            .map(|model| model["name"].clone())
            .collect()
    };

    run.spec.harness = "goose".into();
    assert_eq!(
        names(&run),
        ["beta-mini", "beta-max", "alpha", "alpha-mini"]
    );
    assert_eq!(
        start_of(&run, &models_of(&run)).as_deref(),
        Some("beta-mini")
    );
    run.spec.harness = "codex".into();
    assert_eq!(
        names(&run),
        ["alpha-mini", "beta-max", "beta-mini", "alpha"]
    );
    // A model the policy does not serve, or no start model at all, starts on the first one.
    for harness in ["pi", "kimi"] {
        run.spec.harness = harness.into();
        assert_eq!(
            names(&run),
            ["beta-max", "beta-mini", "alpha", "alpha-mini"]
        );
        assert_eq!(
            start_of(&run, &models_of(&run)).as_deref(),
            Some("beta-max")
        );
    }
}

#[test]
fn an_agent_without_a_start_model_starts_on_the_first_it_speaks() {
    let mut run = run_of(IMAGE);
    let policy = json!({"providers": [
        {"api": "gemini", "models": ["gamma"]},
        {"api": "openai", "models": ["alpha", "alpha-mini"]},
        {"api": "anthropic", "models": ["beta-max", "beta-mini"]},
    ], "start": {"claude": "alpha"}});
    run.policies.insert("model".into(), Some(policy));
    for (harness, first) in [
        ("claude", "beta-max"),
        ("codex", "alpha"),
        ("gemini", "gamma"),
        ("goose", "gamma"),
    ] {
        run.spec.harness = harness.into();
        let models = models_of(&run);
        assert_eq!(start_of(&run, &models).as_deref(), Some(first), "{harness}");
        assert_eq!(models[0]["name"], first, "{harness}");
    }

    run.policies.insert(
        "model".into(),
        Some(json!({"providers": [
            {"api": "openai", "models": ["alpha"]},
        ]})),
    );
    run.spec.harness = "claude".into();
    assert_eq!(start_of(&run, &models_of(&run)), None);
}

#[test]
fn the_token_of_a_subscription_is_found_where_its_secret_is_mounted() {
    let mut run = run_of(IMAGE);
    let policy = json!({"providers": [
        {"api": "openai", "credential": "alpha-key", "models": ["alpha"]},
        {"api": "anthropic", "credential": "claude-token", "models": ["delta"], "subscription": true},
    ]});
    run.policies.insert("model".into(), Some(policy));
    let mounts = BTreeMap::from([
        ("alpha-key".to_owned(), "/run/secrets/alpha".to_owned()),
        ("claude-token".to_owned(), "/run/secrets/claude".to_owned()),
    ]);
    run.spec.harness = "claude".into();

    assert_eq!(subscription_token(&run), Some("claude-token"));
    assert_eq!(subscription_of(&run, &mounts), Some("/run/secrets/claude"));
    assert_eq!(subscription_of(&run, &BTreeMap::new()), None);
    run.policies.insert(
        "model".into(),
        Some(json!({"providers": [
            {"api": "anthropic", "credential": "claude-token", "models": ["delta"]},
        ]})),
    );
    assert_eq!(subscription_token(&run), None);
    assert_eq!(subscription_of(&run, &mounts), None);
}

#[tokio::test]
async fn a_harness_the_runner_does_not_know_fails_before_the_image_is_fetched() {
    let dir = tempfile::tempdir().expect("tempdir");
    let config = config(&dir, "/bin/false", fake_qemu_img(&dir));
    let runtime = QemuRuntime::new(&config).expect("runtime");
    let source = FakeSource::new(IMAGE);

    for harness in ["kiro", "", "Claude", "claude\"; id", "goose session"] {
        let mut run = run_of(IMAGE);
        run.spec.harness = harness.into();
        let outcome = runtime.ensure(&run, &source).await;
        assert!(
            matches!(&outcome, Err(AgentError::Runtime(message)) if message.contains("harness")),
            "{harness:?}: {outcome:?}"
        );
    }
    assert_eq!(source.calls(), 0);
    assert!(vm_dirs(&dir).is_empty());
}

/// A copy of the upper disk as checkpoint `seq` took it, holding `new.txt`, with its diff.
fn checkpoint_copy(vm_dir: &Path, host: &Path, seq: u64) -> VmPaths {
    let paths = VmPaths::new(vm_dir.to_path_buf());
    let at = paths.checkpoint(seq);
    fs::create_dir_all(&at).expect("mkdir");
    let source = at.join("new.src");
    fs::write(&source, "new\n").expect("source");
    fs::set_permissions(&source, fs::Permissions::from_mode(0o644)).expect("chmod");
    ext4_image(
        &at,
        "upper.img",
        "mkdir data\nmkdir work\ncd data\nwrite new.src new.txt\n",
    );
    for scratch in ["new.src", "upper.img.debugfs"] {
        fs::remove_file(at.join(scratch)).expect("scratch");
    }
    let diff = overlay::collect(&paths.checkpoint_upper(seq), host).expect("collect");
    fs::write(
        paths.checkpoint_diff(seq),
        serde_json::to_vec(&diff).expect("json"),
    )
    .expect("diff");
    paths
}

#[tokio::test]
async fn a_checkpoint_merges_from_its_copy_and_keeps_its_record_under_merge() {
    let dir = tempfile::tempdir().expect("tempdir");
    let runtime =
        QemuRuntime::new(&config(&dir, "/bin/false", fake_qemu_img(&dir))).expect("runtime");
    let (vm, vm_dir) = stopped_vm(&dir);
    let host = dir.path().join("alpha");
    fs::create_dir(&host).expect("workspace");
    let mut run = desired_run("run_a", RunStatus::Started);
    with_workspace(&mut run, &host, "rw");
    let paths = checkpoint_copy(&vm_dir, &host, 2);

    let diff = runtime
        .checkpoint(&run, &vm, 2)
        .await
        .expect("checkpoint")
        .expect("taken");
    assert_eq!(diff.entries[0].path, "new.txt");
    let decision = Decision {
        paths: vec!["new.txt".into()],
        ..Decision::default()
    };
    let outcome = runtime
        .merge_checkpoint(&run, &vm, 2, &decision)
        .await
        .expect("merge")
        .expect("applied");

    assert!(matches!(outcome, Outcome::Applied(ref report) if report.applied == ["new.txt"]));
    assert_eq!(
        fs::read_to_string(host.join("new.txt")).expect("merged"),
        "new\n"
    );
    assert!(paths.checkpoint_merge(2).join("result.json").exists());
    assert!(!paths.diff().exists());
}

#[tokio::test]
async fn a_checkpoint_of_a_run_without_a_writable_workspace_is_refused_before_any_copy() {
    let dir = tempfile::tempdir().expect("tempdir");
    let runtime =
        QemuRuntime::new(&config(&dir, "/bin/false", fake_qemu_img(&dir))).expect("runtime");
    let (vm, vm_dir) = stopped_vm(&dir);
    let host = dir.path().join("alpha");
    fs::create_dir(&host).expect("workspace");
    let mut run = desired_run("run_a", RunStatus::Started);
    with_workspace(&mut run, &host, "ro");

    let refused = runtime.checkpoint(&run, &vm, 1).await;

    assert!(matches!(
        refused,
        Err(AgentError::Checkpoint { reason, .. }) if reason == SNAPSHOT_FAILED
    ));
    assert!(!VmPaths::new(vm_dir).checkpoints().exists());
}

#[test]
fn only_the_open_checkpoint_keeps_its_copy() {
    let dir = tempfile::tempdir().expect("tempdir");
    let paths = VmPaths::new(dir.path().to_path_buf());
    for seq in [1, 2] {
        fs::create_dir_all(paths.checkpoint(seq)).expect("mkdir");
        fs::write(paths.checkpoint_upper(seq), "copy").expect("copy");
        fs::write(paths.checkpoint_diff(seq), "{}").expect("diff");
    }

    prune_checkpoints(&paths, Some(2)).expect("prune");
    assert!(!paths.checkpoint_upper(1).exists());
    assert!(paths.checkpoint_diff(1).exists());
    assert!(paths.checkpoint_upper(2).exists());

    prune_checkpoints(&paths, None).expect("prune");
    assert!(!paths.checkpoint_upper(2).exists());
    prune_checkpoints(&VmPaths::new(dir.path().join("none")), None).expect("nothing to prune");
}

#[tokio::test]
async fn destroying_a_vm_archives_its_checkpoints_and_they_are_found_there() {
    let dir = tempfile::tempdir().expect("tempdir");
    let runtime =
        QemuRuntime::new(&config(&dir, "/bin/false", fake_qemu_img(&dir))).expect("runtime");
    let (vm, vm_dir) = stopped_vm(&dir);
    let meta = json!({"vm_id": vm.vm_id, "run_id": "run_a", "image_id": "img_a",
        "digest": "sha256:a", "workspace": "/srv/alpha"});
    fs::write(vm_dir.join("vm.json"), meta.to_string()).expect("meta");
    fs::write(vm_dir.join("upper.img"), "upper").expect("upper");
    let paths = VmPaths::new(vm_dir.clone());
    fs::create_dir_all(paths.checkpoint(3)).expect("mkdir");
    fs::write(paths.checkpoint_diff(3), r#"{"entries": []}"#).expect("diff");
    let runs = dir.path().join("runs");

    assert_eq!(
        checkpoint_of(&runs, "run_a", 3).expect("live").0.dir,
        vm_dir
    );
    runtime.destroy(&vm).await.expect("destroy");

    let archived = runs.join(ARCHIVE_DIR).join(&vm.vm_id);
    let (found, workspace) = checkpoint_of(&runs, "run_a", 3).expect("archived");
    assert_eq!(found.dir, archived);
    assert_eq!(workspace, Some(PathBuf::from("/srv/alpha")));
    assert!(checkpoint_of(&runs, "run_a", 4).is_none());
    assert!(checkpoint_of(&runs, "run_b", 3).is_none());
}

#[tokio::test]
async fn a_slow_copy_leaves_the_pass_and_a_stop_ends_it_and_thaws_the_guest() {
    use tokio::io::AsyncBufReadExt;

    let dir = tempfile::tempdir().expect("tempdir");
    let runtime =
        QemuRuntime::new(&config(&dir, "/bin/false", fake_qemu_img(&dir))).expect("runtime");
    let (vm, vm_dir) = stopped_vm(&dir);
    let host = dir.path().join("alpha");
    fs::create_dir(&host).expect("workspace");
    let mut run = desired_run("run_a", RunStatus::Started);
    with_workspace(&mut run, &host, "rw");
    let paths = VmPaths::new(vm_dir);
    fs::write(paths.upper(), [0; 4096]).expect("upper");
    let guest = tokio::net::UnixListener::bind(paths.control()).expect("control");

    let first = runtime.checkpoint(&run, &vm, 1).await.expect("checkpoint");
    let (port, _) = guest.accept().await.expect("accept");
    let mut lines = tokio::io::BufReader::new(port).lines();
    let asked = lines.next_line().await.expect("read").expect("freeze");
    let again = tokio::time::timeout(Duration::from_millis(500), runtime.checkpoint(&run, &vm, 1))
        .await
        .expect("the second pass waited for the copy")
        .expect("checkpoint");
    runtime.stop(&vm).await.expect("stop");

    assert!(first.is_none() && again.is_none());
    assert!(asked.contains(r#""freeze":"checkpoint-1""#), "{asked}");
    let closed = tokio::time::timeout(Duration::from_secs(5), lines.next_line())
        .await
        .expect("the port stayed open after the stop");
    assert!(matches!(closed, Ok(None)));
}

/// A QMP monitor in run state `status` that obeys `stop` and `cont` and logs what it was asked.
fn paused_monitor(socket: &Path, status: &str) -> Arc<Mutex<Vec<String>>> {
    let log = Arc::new(Mutex::new(Vec::new()));
    let (seen, state) = (Arc::clone(&log), Arc::new(Mutex::new(status.to_owned())));
    let listener = tokio::net::UnixListener::bind(socket).expect("bind");
    tokio::spawn(async move {
        while let Ok((stream, _)) = listener.accept().await {
            let (read, mut write) = stream.into_split();
            let mut lines = tokio::io::BufReader::new(read).lines();
            write.write_all(b"{\"QMP\": {}}\n").await.expect("greeting");
            while let Ok(Some(line)) = lines.next_line().await {
                let asked: Value = serde_json::from_str(&line).expect("json");
                let command = asked["execute"].as_str().expect("execute").to_owned();
                let answer = {
                    let mut state = state.lock().expect("state");
                    match command.as_str() {
                        "query-status" => json!({ "return": { "status": *state } }),
                        "stop" => {
                            *state = "paused".into();
                            json!({ "return": {} })
                        }
                        "cont" => {
                            *state = "running".into();
                            json!({ "return": {} })
                        }
                        _ => json!({ "return": {} }),
                    }
                };
                if command != "qmp_capabilities" {
                    seen.lock().expect("log").push(command);
                }
                write
                    .write_all(format!("{answer}\n").as_bytes())
                    .await
                    .expect("reply");
            }
        }
    });
    log
}

fn held_vm(dir: &TempDir) -> (VmPaths, LocalVm) {
    let paths = VmPaths::new(dir.path().to_path_buf());
    let vm = LocalVm {
        vm_id: "vm_alpha".into(),
        run_id: "run_alpha".into(),
        running: true,
    };
    (paths, vm)
}

#[tokio::test]
async fn a_suspended_run_pauses_its_vm_once() {
    let dir = tempfile::tempdir().expect("tempdir");
    let (paths, vm) = held_vm(&dir);
    let asked = paused_monitor(&paths.qmp(), "running");

    hold(&paths, &vm, true).await.expect("suspend");
    hold(&paths, &vm, true).await.expect("again");

    assert_eq!(
        *asked.lock().expect("log"),
        ["query-status", "stop", "query-status"]
    );
}

#[tokio::test]
async fn a_resumed_run_continues_its_vm_and_tells_the_guest_the_time() {
    let dir = tempfile::tempdir().expect("tempdir");
    let (paths, vm) = held_vm(&dir);
    let asked = paused_monitor(&paths.qmp(), "paused");
    let guest = tokio::net::UnixListener::bind(paths.control()).expect("control");
    let before = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .expect("time")
        .as_secs();

    hold(&paths, &vm, false).await.expect("resume");

    assert_eq!(*asked.lock().expect("log"), ["query-status", "cont"]);
    let (port, _) = guest.accept().await.expect("accept");
    let told = tokio::io::BufReader::new(port)
        .lines()
        .next_line()
        .await
        .expect("read")
        .expect("clock");
    let seconds = serde_json::from_str::<Value>(&told).expect("json")["clock"]
        .as_u64()
        .expect("seconds");
    assert!(seconds >= before && seconds <= before + 5, "{told}");
}

#[tokio::test]
async fn a_vm_qemu_stopped_on_its_own_is_left_alone() {
    let dir = tempfile::tempdir().expect("tempdir");
    let (paths, vm) = held_vm(&dir);
    let asked = paused_monitor(&paths.qmp(), "io-error");

    hold(&paths, &vm, true).await.expect("suspended");
    hold(&paths, &vm, false).await.expect("resumed");

    assert_eq!(
        *asked.lock().expect("log"),
        ["query-status", "query-status"]
    );
}

#[tokio::test]
async fn only_a_serving_run_tells_its_guest_to_serve() {
    let mut run = run_of(IMAGE);
    assert!(session_of(&run).await.get("a2a_serve").is_none());

    run.policies.insert(
        "a2a".into(),
        Some(json!({"peers": [], "max_tasks": 4, "serve": {
            "name": "reviewer", "accept": ["a2apol_alpha"], "max_tasks": 2, "task_timeout_seconds": 300,
        }})),
    );
    assert_eq!(
        serve_of(&run),
        Some(json!({"max_tasks": 2, "task_timeout_seconds": 300}))
    );
    run.policies
        .insert("a2a".into(), Some(json!({"peers": [], "max_tasks": 4})));
    assert_eq!(serve_of(&run), None);
}
