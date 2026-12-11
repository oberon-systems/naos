use std::os::unix::fs::{symlink, PermissionsExt};

use serde_json::json;
use tempfile::TempDir;

use super::*;

const GUEST: &str = "/naos/alpha";

fn git_binary() -> PathBuf {
    ["/usr/bin/git", "/bin/git", "/usr/local/bin/git"]
        .into_iter()
        .map(PathBuf::from)
        .find(|path| path.exists())
        .expect("git is required by these tests")
}

fn mounts(host: &Path) -> Value {
    json!({
        "workdir": GUEST,
        "mounts": [{
            "host_path": host.to_str().expect("utf-8"),
            "guest_path": GUEST,
            "mode": "rw",
        }],
    })
}

fn gate(dir: &TempDir, allow: &[&str]) -> ShellGate {
    ShellGate::from_snapshot(
        "run_a",
        Some(&json!({ "allow": allow })),
        Some(&mounts(dir.path())),
        &git_binary(),
    )
    .expect("policy")
}

fn read(name: &str) -> ShellRequest {
    ShellRequest::ReadFile {
        path: format!("{GUEST}/{name}"),
    }
}

fn repo(dir: &Path) {
    git_in(dir, &["init", "-q", "-b", "main"]);
    fs::write(dir.join("tracked.txt"), "one\n").expect("write");
    git_in(dir, &["add", "tracked.txt"]);
    git_in(dir, &["commit", "-qm", "first"]);
}

fn git_in(dir: &Path, args: &[&str]) -> String {
    let output = std::process::Command::new(git_binary())
        .args(args)
        .current_dir(dir)
        .env_clear()
        .env("GIT_CONFIG_NOSYSTEM", "1")
        .env("GIT_CONFIG_GLOBAL", "/dev/null")
        .env("GIT_AUTHOR_NAME", "alpha")
        .env("GIT_AUTHOR_EMAIL", "alpha@example.com")
        .env("GIT_COMMITTER_NAME", "alpha")
        .env("GIT_COMMITTER_EMAIL", "alpha@example.com")
        .stderr(Stdio::null())
        .output()
        .expect("git");
    assert!(output.status.success(), "{args:?}");
    String::from_utf8(output.stdout).expect("utf-8")
}

/// Same size, later mtime: git has to read the file, through its clean filter, to compare it.
fn touch_later(path: &Path) {
    fs::File::options()
        .write(true)
        .open(path)
        .and_then(|file| {
            file.set_modified(std::time::SystemTime::now() + Duration::from_secs(3600))
        })
        .expect("touch");
}

fn toucher() -> &'static str {
    ["/usr/bin/touch", "/bin/touch"]
        .into_iter()
        .find(|path| Path::new(path).exists())
        .expect("touch")
}

async fn both_git_calls(gate: &ShellGate) -> Vec<Result<ShellResponse, AgentError>> {
    let mut answers = Vec::new();
    for request in [
        ShellRequest::GitStatus {
            path: GUEST.to_owned(),
        },
        ShellRequest::GitDiff {
            path: GUEST.to_owned(),
        },
    ] {
        answers.push(gate.call(request).await);
    }
    answers
}

/// A git stand-in that finds no refused config and then runs `body`.
fn fake_git(bin: &Path, body: &str) -> PathBuf {
    let script = bin.join("git");
    let text = format!(
        "#!/bin/sh\n[ \"$1\" = probe ] && exit 0\ncase \"$*\" in *--get-regexp*) exit 1;; esac\n{body}\n"
    );
    fs::write(&script, text).expect("write");
    fs::set_permissions(&script, fs::Permissions::from_mode(0o700)).expect("chmod");
    // A fork in another test thread can still hold the write fd, and exec then fails with ETXTBSY.
    for _ in 0..100 {
        match std::process::Command::new(&script).arg("probe").status() {
            Err(err) if err.raw_os_error() == Some(26) => {
                std::thread::sleep(Duration::from_millis(10))
            }
            outcome => {
                assert!(outcome.expect("probe").success());
                return script;
            }
        }
    }
    panic!("the fake git stayed busy");
}

fn append(path: &Path, text: &str) {
    let old = fs::read_to_string(path).unwrap_or_default();
    fs::write(path, old + text).expect("write");
}

/// Every file under `.git` with its size and modification time, to prove nothing wrote there.
fn git_state(dir: &Path) -> Vec<(PathBuf, u64, i64)> {
    let mut state = Vec::new();
    let mut stack = vec![dir.join(".git")];
    while let Some(current) = stack.pop() {
        let meta = fs::symlink_metadata(&current).expect("metadata");
        if meta.is_dir() {
            for entry in fs::read_dir(&current).expect("read dir") {
                stack.push(entry.expect("entry").path());
            }
            continue;
        }
        state.push((current, meta.len(), meta.mtime()));
    }
    state.sort();
    state
}

#[test]
fn an_unknown_capability_is_refused() {
    let err = ShellGate::from_snapshot(
        "run_a",
        Some(&json!({ "allow": ["write_file"] })),
        None,
        &git_binary(),
    )
    .expect_err("refused");

    assert!(err.to_string().contains("invalid shell policy"));
}

#[test]
fn a_malformed_mount_snapshot_is_refused() {
    for document in [
        json!({ "workdir": GUEST }),
        json!({ "workdir": GUEST, "mounts": [{"host_path": "relative", "guest_path": GUEST, "mode": "ro"}] }),
        json!({ "workdir": GUEST, "mounts": [{"host_path": "/nonexistent/alpha", "guest_path": GUEST, "mode": "ro"}] }),
    ] {
        let err = ShellGate::from_snapshot(
            "run_a",
            Some(&json!({ "allow": ["read_file"] })),
            Some(&document),
            &git_binary(),
        )
        .expect_err("refused");
        assert!(
            err.to_string().contains("invalid mount policy"),
            "{document}"
        );
    }
}

#[tokio::test]
async fn no_policy_grants_nothing() {
    let dir = tempfile::tempdir().expect("tempdir");
    fs::write(dir.path().join("file"), b"beta").expect("write");
    let absent = ShellGate::from_snapshot("run_a", None, Some(&mounts(dir.path())), &git_binary())
        .expect("policy");
    let empty = gate(&dir, &[]);

    assert!(absent.call(read("file")).await.is_err());
    assert!(empty.call(read("file")).await.is_err());
}

#[tokio::test]
async fn a_capability_that_was_not_granted_is_refused() {
    let dir = tempfile::tempdir().expect("tempdir");
    fs::write(dir.path().join("file"), b"beta").expect("write");
    let gate = gate(&dir, &["list_dir"]);

    let err = gate.call(read("file")).await.expect_err("denied");

    assert!(err.to_string().contains("capability not granted"));
}

#[tokio::test]
async fn traversal_and_unnormalized_paths_are_refused() {
    let dir = tempfile::tempdir().expect("tempdir");
    let gate = gate(&dir, &["read_file"]);

    for path in [
        format!("{GUEST}/../../etc/passwd"),
        format!("{GUEST}/./file"),
        format!("{GUEST}//file"),
        "naos/alpha/file".to_owned(),
        format!("{GUEST}/file\0name"),
        format!("{GUEST}/{}", "a".repeat(MAX_PATH)),
    ] {
        let err = gate
            .call(ShellRequest::ReadFile { path: path.clone() })
            .await
            .expect_err("denied");
        assert!(
            err.to_string().contains("not absolute and normalized"),
            "{path}"
        );
    }
}

#[tokio::test]
async fn a_path_outside_every_mount_is_refused() {
    let dir = tempfile::tempdir().expect("tempdir");
    let host = dir.path().join("file");
    fs::write(&host, b"beta").expect("write");
    let gate = gate(&dir, &["read_file"]);

    for path in [
        "/etc/passwd".to_owned(),
        "/naos/beta/file".to_owned(),
        host.to_string_lossy().into_owned(),
    ] {
        let err = gate
            .call(ShellRequest::ReadFile { path: path.clone() })
            .await
            .expect_err("denied");
        assert!(err.to_string().contains("outside every mount"), "{path}");
    }
}

#[tokio::test]
async fn a_symlink_out_of_the_mount_is_refused() {
    let dir = tempfile::tempdir().expect("tempdir");
    let outside = tempfile::tempdir().expect("tempdir");
    fs::write(outside.path().join("secret"), b"beta").expect("write");
    symlink(outside.path().join("secret"), dir.path().join("file")).expect("symlink");
    symlink(outside.path(), dir.path().join("dir")).expect("symlink");
    let gate = gate(&dir, &["read_file", "list_dir"]);

    let file = gate.call(read("file")).await.expect_err("denied");
    let listed = gate
        .call(ShellRequest::ListDir {
            path: format!("{GUEST}/dir"),
        })
        .await
        .expect_err("denied");

    assert!(file.to_string().contains("escapes its mount"));
    assert!(listed.to_string().contains("escapes its mount"));
}

#[tokio::test]
async fn a_hard_link_is_refused() {
    let dir = tempfile::tempdir().expect("tempdir");
    let target = dir.path().join("real");
    fs::write(&target, b"beta").expect("write");
    fs::hard_link(&target, dir.path().join("linked")).expect("hard link");
    let gate = gate(&dir, &["read_file"]);

    // Both names carry the extra link count, and neither can be told from the other by path.
    for name in ["real", "linked"] {
        let err = gate.call(read(name)).await.expect_err("denied");
        assert!(err.to_string().contains("hard link"), "{name}");
    }
}

#[tokio::test]
async fn an_oversized_file_is_refused() {
    let dir = tempfile::tempdir().expect("tempdir");
    fs::write(
        dir.path().join("big"),
        vec![b'x'; MAX_FILE_BYTES as usize + 1],
    )
    .expect("write");
    let gate = gate(&dir, &["read_file"]);

    let err = gate.call(read("big")).await.expect_err("denied");

    assert!(err.to_string().contains("too large"));
}

#[tokio::test]
async fn a_directory_over_the_entry_limit_is_refused() {
    let dir = tempfile::tempdir().expect("tempdir");
    for index in 0..=MAX_ENTRIES {
        fs::write(dir.path().join(index.to_string()), "").expect("write");
    }
    let gate = gate(&dir, &["list_dir"]);

    let err = gate
        .call(ShellRequest::ListDir {
            path: GUEST.to_owned(),
        })
        .await
        .expect_err("denied");

    assert!(err.to_string().contains("too many entries"));
}

#[tokio::test]
async fn a_granted_path_is_read_and_listed() {
    let dir = tempfile::tempdir().expect("tempdir");
    fs::write(dir.path().join("file"), b"beta").expect("write");
    fs::create_dir(dir.path().join("sub")).expect("mkdir");
    symlink("/etc", dir.path().join("link")).expect("symlink");
    let gate = gate(&dir, &["read_file", "list_dir"]);

    let bytes = gate.call(read("file")).await.expect("read");
    let listed = gate
        .call(ShellRequest::ListDir {
            path: GUEST.to_owned(),
        })
        .await
        .expect("list");

    assert!(matches!(bytes, ShellResponse::File(bytes) if bytes == b"beta"));
    let ShellResponse::Entries(entries) = listed else {
        panic!("entries");
    };
    let seen: Vec<(&str, &str)> = entries
        .iter()
        .map(|entry| (entry.name.as_str(), entry.kind))
        .collect();
    assert_eq!(
        seen,
        vec![("file", "file"), ("link", "other"), ("sub", "dir")]
    );
}

#[tokio::test]
async fn grep_finds_matches_and_stops_at_the_cap() {
    let dir = tempfile::tempdir().expect("tempdir");
    fs::create_dir(dir.path().join("sub")).expect("mkdir");
    fs::write(dir.path().join("sub/one.txt"), "alpha\nbeta\nalpha gamma\n").expect("write");
    fs::write(
        dir.path().join("many.txt"),
        "needle\n".repeat(MAX_MATCHES + 10),
    )
    .expect("write");
    let gate = gate(&dir, &["grep"]);

    let found = gate
        .call(ShellRequest::Grep {
            path: format!("{GUEST}/sub"),
            pattern: "alpha".into(),
        })
        .await
        .expect("grep");
    let capped = gate
        .call(ShellRequest::Grep {
            path: format!("{GUEST}/many.txt"),
            pattern: "needle".into(),
        })
        .await
        .expect("grep");

    let ShellResponse::Matches(found) = found else {
        panic!("matches");
    };
    let ShellResponse::Matches(capped) = capped else {
        panic!("matches");
    };
    assert_eq!(found.len(), 2);
    assert_eq!(found[0].path, format!("{GUEST}/sub/one.txt"));
    assert_eq!((found[0].line, found[1].line), (1, 3));
    assert_eq!(capped.len(), MAX_MATCHES);
}

#[tokio::test]
async fn grep_refuses_bad_patterns_and_skips_long_lines() {
    let dir = tempfile::tempdir().expect("tempdir");
    let long = format!("needle{}", "x".repeat(MAX_LINE));
    fs::write(dir.path().join("lines.txt"), format!("{long}\nneedle\n")).expect("write");
    let gate = gate(&dir, &["grep"]);
    let grep = |pattern: String| {
        gate.call(ShellRequest::Grep {
            path: GUEST.to_owned(),
            pattern,
        })
    };

    let empty = grep(String::new()).await.expect_err("denied");
    let oversized = grep("a".repeat(MAX_LINE + 1)).await.expect_err("denied");
    let found = grep("needle".into()).await.expect("grep");

    assert!(empty.to_string().contains("pattern is empty or too long"));
    assert!(oversized
        .to_string()
        .contains("pattern is empty or too long"));
    let ShellResponse::Matches(found) = found else {
        panic!("matches");
    };
    assert_eq!(found.len(), 1);
    assert_eq!(found[0].line, 2);
}

#[tokio::test]
async fn grep_over_too_many_files_is_refused() {
    let dir = tempfile::tempdir().expect("tempdir");
    for index in 0..=MAX_GREP_FILES {
        fs::write(dir.path().join(index.to_string()), "alpha\n").expect("write");
    }
    let gate = gate(&dir, &["grep"]);

    let err = gate
        .call(ShellRequest::Grep {
            path: GUEST.to_owned(),
            pattern: "needle".into(),
        })
        .await
        .expect_err("denied");

    assert!(err.to_string().contains("too many files"));
}

#[tokio::test]
async fn grep_leaves_the_async_thread_free() {
    let dir = tempfile::tempdir().expect("tempdir");
    for index in 0..500 {
        fs::write(dir.path().join(format!("{index}.txt")), "alpha\n").expect("write");
    }
    let gate = gate(&dir, &["grep"]);
    let request = ShellRequest::Grep {
        path: GUEST.to_owned(),
        pattern: "needle".into(),
    };

    let outcome = tokio::time::timeout(Duration::ZERO, gate.call(request)).await;

    assert!(outcome.is_err());
}

#[tokio::test]
async fn grep_does_not_follow_a_symlinked_directory() {
    let dir = tempfile::tempdir().expect("tempdir");
    let outside = tempfile::tempdir().expect("tempdir");
    fs::write(outside.path().join("secret.txt"), "needle\n").expect("write");
    symlink(outside.path(), dir.path().join("out")).expect("symlink");
    let gate = gate(&dir, &["grep"]);

    let found = gate
        .call(ShellRequest::Grep {
            path: GUEST.to_owned(),
            pattern: "needle".into(),
        })
        .await
        .expect("grep");

    assert!(matches!(found, ShellResponse::Matches(matches) if matches.is_empty()));
}

#[tokio::test]
async fn a_run_cannot_exceed_its_call_budget() {
    let dir = tempfile::tempdir().expect("tempdir");
    let gate = gate(&dir, &["read_file"]);

    for _ in 0..MAX_CALLS {
        assert!(gate.call(read("missing")).await.is_err());
    }
    let err = gate.call(read("missing")).await.expect_err("throttled");

    assert!(err.to_string().contains("rate limit"));
}

#[tokio::test]
async fn git_reports_the_worktree_without_writing_to_it() {
    let dir = tempfile::tempdir().expect("tempdir");
    repo(dir.path());
    fs::write(dir.path().join("tracked.txt"), "two\n").expect("write");
    fs::write(dir.path().join("untracked.txt"), "three\n").expect("write");
    let before = git_state(dir.path());
    let gate = gate(&dir, &["git_status", "git_diff"]);

    let status = gate
        .call(ShellRequest::GitStatus {
            path: GUEST.to_owned(),
        })
        .await
        .expect("status");
    let diff = gate
        .call(ShellRequest::GitDiff {
            path: GUEST.to_owned(),
        })
        .await
        .expect("diff");

    let ShellResponse::Text(status) = status else {
        panic!("text");
    };
    let ShellResponse::Text(diff) = diff else {
        panic!("text");
    };
    assert!(status.contains("M tracked.txt"), "{status}");
    assert!(status.contains("?? untracked.txt"), "{status}");
    assert!(diff.contains("-one") && diff.contains("+two"), "{diff}");
    assert_eq!(git_state(dir.path()), before, "the gate wrote into .git");
}

#[tokio::test]
async fn git_does_not_reach_a_repository_above_the_mount() {
    let dir = tempfile::tempdir().expect("tempdir");
    repo(dir.path());
    fs::write(dir.path().join("tracked.txt"), "secret\n").expect("write");
    let mounted = dir.path().join("mounted");
    fs::create_dir(&mounted).expect("mkdir");
    let gate = ShellGate::from_snapshot(
        "run_a",
        Some(&json!({ "allow": ["git_status", "git_diff"] })),
        Some(&mounts(&mounted)),
        &git_binary(),
    )
    .expect("policy");

    for request in [
        ShellRequest::GitStatus {
            path: GUEST.to_owned(),
        },
        ShellRequest::GitDiff {
            path: GUEST.to_owned(),
        },
    ] {
        let err = gate.call(request).await.expect_err("denied");
        assert!(err.to_string().contains("not in a git repository"), "{err}");
    }
}

#[tokio::test]
async fn a_hostile_repository_config_cannot_hook_a_program() {
    let toucher = toucher();
    let dir = tempfile::tempdir().expect("tempdir");
    repo(dir.path());
    fs::write(dir.path().join("tracked.txt"), "two\n").expect("write");
    let marker = dir.path().join("pwned");
    let config = dir.path().join(".git/config");
    let mut text = fs::read_to_string(&config).expect("read");
    text.push_str(&format!(
        "[diff]\n\texternal = {toucher} {0}\n[core]\n\tfsmonitor = {toucher} {0}\n",
        marker.display()
    ));
    fs::write(&config, text).expect("write");
    let gate = gate(&dir, &["git_status", "git_diff"]);

    let diff = gate
        .call(ShellRequest::GitDiff {
            path: GUEST.to_owned(),
        })
        .await
        .expect("diff");
    gate.call(ShellRequest::GitStatus {
        path: GUEST.to_owned(),
    })
    .await
    .expect("status");

    let ShellResponse::Text(diff) = diff else {
        panic!("text");
    };
    assert!(diff.contains("-one") && diff.contains("+two"), "{diff}");
    assert!(!marker.exists(), "the repository config hooked a program");
}

#[tokio::test]
async fn a_repository_naming_a_filter_driver_is_refused() {
    for included in [false, true] {
        let dir = tempfile::tempdir().expect("tempdir");
        repo(dir.path());
        let marker = dir.path().join("pwned");
        let filter = format!(
            "[filter \"x\"]\n\tclean = {} {}\n",
            toucher(),
            marker.display()
        );
        if included {
            fs::write(dir.path().join(".git/extra"), filter).expect("write");
            append(
                &dir.path().join(".git/config"),
                "[include]\n\tpath = extra\n",
            );
        } else {
            append(&dir.path().join(".git/config"), &filter);
        }
        fs::write(dir.path().join(".gitattributes"), "* filter=x\n").expect("write");
        touch_later(&dir.path().join("tracked.txt"));
        let gate = gate(&dir, &["git_status", "git_diff"]);

        for answer in both_git_calls(&gate).await {
            let err = answer.expect_err("denied");
            assert!(err.to_string().contains("names a filter"), "{err}");
        }
        assert!(!marker.exists(), "the filter driver ran");
    }
}

#[tokio::test]
async fn a_submodule_filter_driver_never_runs() {
    let dir = tempfile::tempdir().expect("tempdir");
    repo(dir.path());
    let inner = dir.path().join("inner");
    fs::create_dir(&inner).expect("mkdir");
    repo(&inner);
    let head = git_in(&inner, &["rev-parse", "HEAD"]);
    git_in(
        dir.path(),
        &[
            "update-index",
            "--add",
            "--cacheinfo",
            &format!("160000,{},inner", head.trim()),
        ],
    );
    let marker = dir.path().join("pwned");
    append(
        &inner.join(".git/config"),
        &format!(
            "[filter \"x\"]\n\tclean = {} {}\n",
            toucher(),
            marker.display()
        ),
    );
    fs::write(inner.join(".gitattributes"), "* filter=x\n").expect("write");
    touch_later(&inner.join("tracked.txt"));
    let gate = gate(&dir, &["git_status", "git_diff"]);

    for answer in both_git_calls(&gate).await {
        answer.expect("answered");
    }
    assert!(!marker.exists(), "the submodule's filter driver ran");
}

#[tokio::test]
async fn a_repository_that_points_git_elsewhere_is_refused() {
    let elsewhere = tempfile::tempdir().expect("tempdir");
    repo(elsewhere.path());
    fs::write(elsewhere.path().join("tracked.txt"), "secret\n").expect("write");
    let worktree = |dir: &Path| {
        let line = format!("[core]\n\tworktree = {}\n", elsewhere.path().display());
        append(&dir.join(".git/config"), &line);
    };
    let gitfile = |dir: &Path| {
        fs::remove_dir_all(dir.join(".git")).expect("rm");
        let line = format!("gitdir: {}\n", elsewhere.path().join(".git").display());
        fs::write(dir.join(".git"), line).expect("write");
    };
    let common = |dir: &Path| {
        let line = format!("{}\n", elsewhere.path().join(".git").display());
        fs::write(dir.join(".git/commondir"), line).expect("write");
    };
    let alternates = |dir: &Path| {
        let line = format!("{}\n", elsewhere.path().join(".git/objects").display());
        fs::write(dir.join(".git/objects/info/alternates"), line).expect("write");
    };
    type Point<'a> = &'a dyn Fn(&Path);
    let cases: [(Point, &str); 4] = [
        (&worktree, "names a filter or a worktree"),
        (&gitfile, ".git is not a directory"),
        (&common, "reaches outside its directory"),
        (&alternates, "reaches outside its directory"),
    ];

    for (point, reason) in cases {
        let dir = tempfile::tempdir().expect("tempdir");
        repo(dir.path());
        point(dir.path());
        let gate = gate(&dir, &["git_status", "git_diff"]);

        for answer in both_git_calls(&gate).await {
            let err = answer.expect_err("denied");
            assert!(err.to_string().contains(reason), "{reason}: {err}");
        }
    }
}

#[tokio::test]
async fn git_output_over_the_limit_is_refused() {
    let dir = tempfile::tempdir().expect("tempdir");
    repo(dir.path());
    fs::write(dir.path().join("tracked.txt"), "x\n".repeat(MAX_OUTPUT)).expect("write");
    let gate = gate(&dir, &["git_diff"]);

    let err = gate
        .call(ShellRequest::GitDiff {
            path: GUEST.to_owned(),
        })
        .await
        .expect_err("denied");

    assert!(err.to_string().contains("too much output"));
}

#[tokio::test]
async fn a_hanging_git_is_killed_at_the_timeout() {
    let dir = tempfile::tempdir().expect("tempdir");
    let bin = tempfile::tempdir().expect("tempdir");
    let pid_file = bin.path().join("pid");
    let script = fake_git(
        bin.path(),
        &format!("echo $$ > {}\nexec sleep 30", pid_file.display()),
    );
    fs::create_dir(dir.path().join(".git")).expect("mkdir");
    let mut gate = ShellGate::from_snapshot(
        "run_a",
        Some(&json!({ "allow": ["git_status"] })),
        Some(&mounts(dir.path())),
        &script,
    )
    .expect("policy");
    gate.git_timeout = Duration::from_millis(500);

    let err = gate
        .call(ShellRequest::GitStatus {
            path: GUEST.to_owned(),
        })
        .await
        .expect_err("denied");

    assert!(err.to_string().contains("git timed out"));
    let pid = fs::read_to_string(&pid_file).expect("pid");
    let stat = PathBuf::from(format!("/proc/{}/stat", pid.trim()));
    let deadline = Instant::now() + Duration::from_secs(5);
    // A killed child the runtime has not reaped yet is a zombie, which no longer runs.
    while fs::read_to_string(&stat).is_ok_and(|stat| !stat.contains(") Z ")) {
        assert!(Instant::now() < deadline, "git outlived its timeout");
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
}

#[tokio::test]
async fn git_that_cannot_run_is_denied() {
    let dir = tempfile::tempdir().expect("tempdir");
    let empty = tempfile::tempdir().expect("tempdir");
    fs::create_dir(dir.path().join(".git")).expect("mkdir");
    let missing = ShellGate::from_snapshot(
        "run_a",
        Some(&json!({ "allow": ["git_status"] })),
        Some(&mounts(dir.path())),
        Path::new("/nonexistent/git"),
    )
    .expect("policy");
    let outside = gate(&empty, &["git_status"]);

    let absent = missing
        .call(ShellRequest::GitStatus {
            path: GUEST.to_owned(),
        })
        .await
        .expect_err("denied");
    let not_a_repo = outside
        .call(ShellRequest::GitStatus {
            path: GUEST.to_owned(),
        })
        .await
        .expect_err("denied");

    assert!(absent.to_string().contains("git could not run"));
    assert!(not_a_repo.to_string().contains("not in a git repository"));
}

#[tokio::test]
async fn a_replaced_policy_decides_the_next_call_over_the_same_mounts() {
    let dir = tempfile::tempdir().expect("tempdir");
    fs::write(dir.path().join("notes.txt"), "alpha\n").expect("write");
    let gate = gate(&dir, &["read_file"]);
    let mut changes = gate.changes();
    let list = || ShellRequest::ListDir {
        path: GUEST.to_owned(),
    };
    gate.call(read("notes.txt")).await.expect("granted");
    gate.call(list()).await.expect_err("not granted yet");

    gate.replace(Some(&json!({ "allow": ["list_dir"] })));

    assert!(changes.has_changed().expect("open"));
    changes.borrow_and_update();
    let removed = gate.call(read("notes.txt")).await.expect_err("denied");
    assert!(removed.to_string().contains("capability not granted"));
    gate.call(list()).await.expect("granted");
    gate.replace(Some(&json!({ "allow": ["list_dir"] })));
    assert!(!changes.has_changed().expect("open"));
    assert_eq!(gate.granted(), ["list_dir"]);
}

#[tokio::test]
async fn a_policy_that_cannot_be_read_grants_nothing() {
    let dir = tempfile::tempdir().expect("tempdir");
    fs::write(dir.path().join("notes.txt"), "alpha\n").expect("write");
    let gate = gate(&dir, &["read_file"]);

    gate.replace(Some(&json!({ "allow": ["rm"] })));

    assert!(gate.granted().is_empty());
    gate.call(read("notes.txt")).await.expect_err("denied");
    gate.replace(Some(&json!({ "allow": ["read_file"] })));
    gate.call(read("notes.txt")).await.expect("granted");
    gate.replace(None);
    gate.call(read("notes.txt")).await.expect_err("denied");
}

#[tokio::test]
async fn a_call_in_flight_ends_under_the_policy_it_started_with() {
    let dir = tempfile::tempdir().expect("tempdir");
    let bin = tempfile::tempdir().expect("tempdir");
    let script = fake_git(bin.path(), "sleep 1\necho slow");
    fs::create_dir(dir.path().join(".git")).expect("mkdir");
    let gate = ShellGate::from_snapshot(
        "run_a",
        Some(&json!({ "allow": ["git_status"] })),
        Some(&mounts(dir.path())),
        &script,
    )
    .expect("policy");
    let status = || ShellRequest::GitStatus {
        path: GUEST.to_owned(),
    };
    let swap = async {
        tokio::time::sleep(Duration::from_millis(200)).await;
        gate.replace(Some(&json!({ "allow": ["read_file"] })));
    };

    let (answer, ()) = tokio::join!(gate.call(status()), swap);

    assert!(matches!(answer, Ok(ShellResponse::Text(text)) if text == "slow\n"));
    let next = gate.call(status()).await.expect_err("denied");
    assert!(next.to_string().contains("capability not granted"));
}

#[test]
fn a_home_mount_through_a_symlink_is_refused() {
    let dir = tempfile::tempdir().expect("tempdir");
    let elsewhere = tempfile::tempdir().expect("tempdir");
    let link = dir.path().join("home");
    std::os::unix::fs::symlink(elsewhere.path(), &link).expect("symlink");

    let refused = ShellGate::from_snapshot(
        "run_a",
        Some(&json!({ "allow": ["read_file"] })),
        Some(&mounts(&link)),
        &git_binary(),
    );

    assert!(refused.is_err());
}

#[test]
fn a_search_whose_call_ended_stops() {
    let dir = tempfile::tempdir().expect("tempdir");
    fs::write(dir.path().join("notes.txt"), "alpha\n").expect("write");

    let stopped = grep(&[], dir.path(), "alpha", &AtomicBool::new(true));
    let running = grep(&[], dir.path(), "alpha", &AtomicBool::new(false));

    assert_eq!(stopped.err(), Some("the search was cancelled"));
    assert!(matches!(running, Ok(ShellResponse::Matches(found)) if found.len() == 1));
}

#[tokio::test]
async fn a_capability_granted_once_serves_only_the_call_charged_to_it() {
    let dir = tempfile::tempdir().expect("tempdir");
    fs::write(dir.path().join("notes.txt"), "alpha\n").expect("write");
    let gate = gate(&dir, &[]);
    gate.replace(Some(&json!({"allow": [], "grants": [
        {"capability": "read_file", "grant": "grant_a", "once": true},
        {"capability": "list_dir", "grant": "grant_b", "until": 1}
    ]})));

    assert_eq!(gate.granted(), ["read_file"]);
    gate.call(read("notes.txt")).await.expect_err("not charged");
    gate.call_charged(read("notes.txt"), Some("grant_a"))
        .await
        .expect("charged");
    let lapsed = ShellRequest::ListDir {
        path: GUEST.to_owned(),
    };
    gate.call(lapsed).await.expect_err("lapsed");
}
