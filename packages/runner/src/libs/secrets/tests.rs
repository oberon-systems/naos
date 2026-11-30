use std::ffi::CString;
use std::io::{Read, Write};
use std::net::Shutdown;
use std::os::unix::net::UnixStream;
use std::sync::Arc;

use fuse_backend_rs::abi::fuse_abi::{Attr, CreateIn, OpenOptions, SetattrValid};
use fuse_backend_rs::api::filesystem::{Context, FileSystem};

use super::fs::{SecretFs, ROOT};
use super::*;

const ALPHA: u64 = 2;
const BETA: u64 = 3;
const LATER: u64 = u64::MAX;

fn held(value: &str, expires_at: u64) -> RunCredential {
    RunCredential {
        value: value.into(),
        expires_at,
    }
}

fn values(entries: &[(&str, &str, u64)]) -> BTreeMap<String, RunCredential> {
    entries
        .iter()
        .map(|(name, value, until)| ((*name).to_owned(), held(value, *until)))
        .collect()
}

fn share() -> (Arc<Store>, SecretFs) {
    let store = Arc::new(Store::new(vec!["alpha".into(), "beta".into()]));
    store.replace(values(&[("alpha", "value-alpha", LATER)]));
    (Arc::clone(&store), SecretFs(store))
}

fn name(text: &str) -> CString {
    CString::new(text).expect("name")
}

fn code<T>(result: io::Result<T>) -> Option<i32> {
    result.err().and_then(|err| err.raw_os_error())
}

fn open(fs: &SecretFs, inode: u64, flags: i32) -> io::Result<OpenOptions> {
    fs.open(&Context::default(), inode, flags as u32, 0)
        .map(|(_, options, _)| options)
}

#[test]
fn a_file_is_read_whole_in_parts_and_past_its_end() {
    let (_, fs) = share();

    assert_eq!(fs.bytes(ALPHA, 0, 4096).expect("whole"), b"value-alpha");
    assert_eq!(fs.bytes(ALPHA, 6, 3).expect("part"), b"alp");
    for offset in [11, 12, u64::MAX] {
        assert_eq!(
            fs.bytes(ALPHA, offset, u32::MAX).expect("past the end"),
            b""
        );
    }
}

#[test]
fn only_the_agent_may_read_and_nothing_is_cached() {
    let (_, fs) = share();
    let ctx = Context::default();

    let found = fs.lookup(&ctx, ROOT, &name("alpha")).expect("lookup");
    let (stat, timeout) = fs.getattr(&ctx, ALPHA, None).expect("getattr");
    let (root, _) = fs.getattr(&ctx, ROOT, None).expect("root");

    assert_eq!((found.inode, found.attr.st_size), (ALPHA, 11));
    assert_eq!(
        (stat.st_mode, stat.st_uid, stat.st_gid),
        (0o100_400, 1000, 1000)
    );
    assert_eq!((root.st_mode, root.st_uid), (0o040_555, 0));
    assert!(timeout.is_zero() && found.attr_timeout.is_zero() && found.entry_timeout.is_zero());
    assert_eq!(
        open(&fs, ALPHA, libc::O_RDONLY).expect("open"),
        OpenOptions::DIRECT_IO
    );
}

#[test]
fn a_value_that_is_taken_away_cannot_be_read_even_from_an_open_file() {
    let (store, fs) = share();
    open(&fs, ALPHA, libc::O_RDONLY).expect("open");

    store.forget();

    assert_eq!(code(open(&fs, ALPHA, libc::O_RDONLY)), Some(libc::EACCES));
    assert_eq!(code(fs.bytes(ALPHA, 0, 64)), Some(libc::EACCES));
    let (stat, _) = fs.getattr(&Context::default(), ALPHA, None).expect("stat");
    assert_eq!(stat.st_size, 0);

    store.replace(values(&[("alpha", "a-much-longer-value", LATER)]));
    assert_eq!(
        fs.bytes(ALPHA, 0, 64).expect("again"),
        b"a-much-longer-value"
    );
}

#[test]
fn a_replace_drops_what_it_leaves_out_and_what_was_never_mounted() {
    let (store, fs) = share();

    store.replace(values(&[
        ("beta", "value-beta", LATER),
        ("gamma", "x", LATER),
    ]));

    assert_eq!(code(fs.bytes(ALPHA, 0, 64)), Some(libc::EACCES));
    assert_eq!(fs.bytes(BETA, 0, 64).expect("beta"), b"value-beta");
    assert_eq!(store.values.read().expect("values").len(), 1);
    assert_eq!(code(store.read("gamma", |_| ())), Some(libc::EACCES));
}

#[test]
fn an_expired_value_cannot_be_read() {
    let (store, fs) = share();
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .expect("clock")
        .as_secs();

    for (until, readable) in [(0, false), (now, false), (now + 60, true)] {
        store.replace(values(&[("alpha", "value-alpha", until)]));
        assert_eq!(fs.bytes(ALPHA, 0, 64).is_ok(), readable, "until {until}");
        assert_eq!(open(&fs, ALPHA, libc::O_RDONLY).is_ok(), readable);
    }
}

#[test]
fn only_the_mounted_names_exist() {
    let (_, fs) = share();
    let ctx = Context::default();

    for other in ["gamma", "alph", "alpha2", "..", ".", ""] {
        assert_eq!(
            code(fs.lookup(&ctx, ROOT, &name(other))),
            Some(libc::ENOENT),
            "{other:?}"
        );
    }
    assert_eq!(
        code(fs.lookup(&ctx, ALPHA, &name("beta"))),
        Some(libc::ENOTDIR)
    );
    for inode in [0, 4, u64::MAX] {
        assert_eq!(code(fs.getattr(&ctx, inode, None)), Some(libc::ENOENT));
        assert_eq!(code(fs.bytes(inode, 0, 64)), Some(libc::ENOENT));
        assert_eq!(code(open(&fs, inode, libc::O_RDONLY)), Some(libc::ENOENT));
    }
    assert_eq!(code(fs.bytes(ROOT, 0, 64)), Some(libc::EISDIR));
}

#[test]
fn a_listing_resumes_where_the_buffer_was_full() {
    let (_, fs) = share();
    let list = |offset: u64, room: usize| {
        let mut seen = Vec::new();
        fs.readdir(&Context::default(), ROOT, 0, 4096, offset, &mut |entry| {
            if seen.len() == room {
                return Ok(0);
            }
            seen.push((entry.ino, entry.offset, entry.name.to_vec()));
            Ok(1)
        })
        .expect("readdir");
        seen
    };

    let (alpha, beta) = ((ALPHA, 1, b"alpha".to_vec()), (BETA, 2, b"beta".to_vec()));
    assert_eq!(list(0, 9), [alpha.clone(), beta.clone()]);
    assert_eq!(list(0, 1), [alpha]);
    assert_eq!(list(1, 9), [beta]);
    assert!(list(2, 9).is_empty() && list(u64::MAX, 9).is_empty());
}

#[test]
fn every_change_is_refused_as_on_a_read_only_filesystem() {
    let (_, fs) = share();
    let (ctx, new) = (Context::default(), name("new"));
    let alpha = name("alpha");
    let stat = Attr::default().into();

    for flags in [
        libc::O_WRONLY,
        libc::O_RDWR,
        libc::O_RDONLY | libc::O_TRUNC,
        libc::O_RDONLY | libc::O_APPEND,
    ] {
        assert_eq!(
            code(open(&fs, ALPHA, flags)),
            Some(libc::EROFS),
            "{flags:#o}"
        );
    }
    let refused = [
        (
            "setattr",
            code(fs.setattr(&ctx, ALPHA, stat, None, SetattrValid::MODE)),
        ),
        ("symlink", code(fs.symlink(&ctx, &new, ROOT, &new))),
        ("mknod", code(fs.mknod(&ctx, ROOT, &new, 0, 0, 0))),
        ("mkdir", code(fs.mkdir(&ctx, ROOT, &new, 0, 0))),
        ("unlink", code(fs.unlink(&ctx, ROOT, &alpha))),
        ("rmdir", code(fs.rmdir(&ctx, ROOT, &alpha))),
        ("rename", code(fs.rename(&ctx, ROOT, &alpha, ROOT, &new, 0))),
        ("link", code(fs.link(&ctx, ALPHA, ROOT, &new))),
        (
            "create",
            code(fs.create(&ctx, ROOT, &new, CreateIn::default())),
        ),
        ("fallocate", code(fs.fallocate(&ctx, ALPHA, 0, 0, 0, 1))),
        ("setxattr", code(fs.setxattr(&ctx, ALPHA, &new, b"x", 0))),
        ("removexattr", code(fs.removexattr(&ctx, ALPHA, &new))),
    ];
    for (what, answer) in refused {
        assert_eq!(answer, Some(libc::EROFS), "{what}");
    }
    assert_eq!(fs.bytes(ALPHA, 0, 64).expect("unchanged"), b"value-alpha");
}

/// Runs `talk` as the runner against a live connection, and gives the store once it has ended.
fn followed(talk: impl FnOnce(&mut UnixStream, &Store)) -> (Arc<Store>, io::Result<()>) {
    let (store, _) = share();
    store.forget();
    let (mut runner, helper) = UnixStream::pair().expect("pair");
    let wait = Some(std::time::Duration::from_secs(5));
    runner.set_read_timeout(wait).expect("timeout");
    let held = Arc::clone(&store);
    let serving = std::thread::spawn(move || server::follow(&held, &helper));
    talk(&mut runner, &store);
    let _ = runner.shutdown(Shutdown::Both);
    (store, serving.join().expect("helper"))
}

fn send(runner: &mut UnixStream, line: &str) -> Vec<u8> {
    runner.write_all(line.as_bytes()).expect("send");
    let mut answer = [0; 3];
    let read = runner.read(&mut answer).expect("an answer or the end");
    answer[..read].to_vec()
}

#[test]
fn values_last_as_long_as_the_connection_of_the_runner() {
    let (store, ended) = followed(|runner, store| {
        let first = r#"{"alpha":{"value":"one\n","expires_at":9999999999}}"#;
        assert_eq!(send(runner, &format!("{first}\n")), server::TAKEN);
        assert!(store.read("alpha", |value| value == b"one\n").expect("one"));

        assert_eq!(send(runner, "{}\n"), server::TAKEN);
        assert_eq!(code(store.read("alpha", |_| ())), Some(libc::EACCES));

        assert_eq!(send(runner, &format!("{first}\n")), server::TAKEN);
    });

    ended.expect("a clean end");
    assert_eq!(code(store.read("alpha", |_| ())), Some(libc::EACCES));
    assert!(store.values.read().expect("values").is_empty());
}

#[test]
fn a_bad_message_ends_the_connection_and_the_values_without_naming_them() {
    let good = r#"{"alpha":{"value":"canary-alpha","expires_at":9999999999}}"#;
    for bad in [
        "canary-beta\n",
        "\n",
        "[]\n",
        "{\"alpha\":{\"value\":\"canary-beta\"}}\n",
        "{\"alpha\":{\"value\":\"canary-beta\",\"expires_at\":1,\"mode\":1}}\n",
    ] {
        let (store, ended) = followed(|runner, _| {
            assert_eq!(send(runner, &format!("{good}\n")), server::TAKEN);
            assert_eq!(send(runner, bad), b"", "{bad:?}");
        });
        let err = ended.expect_err("refused").to_string();
        assert!(!err.contains("canary"), "{err}");
        assert!(store.values.read().expect("values").is_empty(), "{bad:?}");
    }
}

#[test]
fn a_message_that_was_cut_is_not_taken() {
    let (store, ended) = followed(|runner, store| {
        let whole = r#"{"alpha":{"value":"one","expires_at":9999999999}}"#;
        runner.write_all(whole.as_bytes()).expect("send");
        runner.shutdown(Shutdown::Write).expect("cut");
        assert_eq!(runner.read(&mut [0; 3]).expect("the end"), 0);
        assert_eq!(code(store.read("alpha", |_| ())), Some(libc::EACCES));
    });

    assert!(ended.is_err());
    assert!(store.values.read().expect("values").is_empty());
}

fn paths(entries: &[(&str, &str)]) -> BTreeMap<String, String> {
    entries
        .iter()
        .map(|(name, path)| ((*name).to_owned(), (*path).to_owned()))
        .collect()
}

#[test]
fn mount_paths_are_checked_again_whatever_the_api_sends() {
    let long = format!("/run/secrets/{}", "a".repeat(243));
    for path in [
        "",
        "/",
        "alpha",
        "/etc/passwd",
        "/run/naos/agent.env",
        "/run/secrets",
        "/run/secrets/",
        "/run/secrets/../naos/mcp",
        "/run/secrets/./a",
        "/run/secrets//a",
        "/run/secrets/a/",
        "/run/secrets/a b",
        "/run/secrets/a=b",
        "/run/secrets/a\n",
        "/run/secrets/$(id)",
        "/run/secrets/-a",
        "/home/beta/a",
        &long,
    ] {
        assert!(check(&paths(&[("alpha", path)])).is_err(), "{path:?}");
    }
    for name in ["", "-v", ".", "..", "a/b", "a b", "a=b"] {
        assert!(
            check(&paths(&[(name, "/run/secrets/a")])).is_err(),
            "{name:?}"
        );
    }
    for path in [
        "/run/secrets/a",
        "/run/secrets/a/b.json",
        "/home/naos/.alpha/token.json",
    ] {
        check(&paths(&[("alpha-1.key_2", path)])).expect(path);
    }
    check(&BTreeMap::new()).expect("none");
}

#[test]
fn two_mounts_never_share_a_path_or_sit_inside_one_another() {
    let pair = |a, b| {
        check(&paths(&[
            ("alpha", a),
            ("beta", b),
            ("gamma", "/run/secrets/a-c"),
        ]))
    };

    assert!(pair("/run/secrets/a", "/run/secrets/a").is_err());
    assert!(pair("/run/secrets/a", "/run/secrets/a/b").is_err());
    assert!(pair("/run/secrets/a/b/c", "/run/secrets/a").is_err());
    pair("/run/secrets/a", "/run/secrets/ab").expect("a longer name is another file");
    pair("/run/secrets/x/a", "/run/secrets/x/b").expect("neighbours");
}

#[test]
fn the_guest_is_told_names_and_paths_only() {
    let mounts = paths(&[("beta", "/run/secrets/b"), ("alpha", "/home/naos/a")]);

    assert_eq!(listed(&mounts), "alpha=/home/naos/a beta=/run/secrets/b");
    assert_eq!(listed(&BTreeMap::new()), "");
}

async fn eventually(what: &str, met: impl Fn() -> bool) {
    for _ in 0..200 {
        if met() {
            return;
        }
        tokio::time::sleep(std::time::Duration::from_millis(10)).await;
    }
    panic!("never happened: {what}");
}

#[tokio::test]
async fn the_link_carries_every_change_and_its_end_takes_the_values_away() {
    let dir = tempfile::tempdir().expect("tempdir");
    let control = dir.path().join("values.sock");
    let listener = std::os::unix::net::UnixListener::bind(&control).expect("bind");
    let store = Arc::new(Store::new(vec!["alpha".into()]));
    let served = Arc::clone(&store);
    std::thread::spawn(move || {
        while let Ok((stream, _)) = listener.accept() {
            let _ = server::follow(&served, &stream);
        }
    });
    let holds = |text: &'static str| {
        let store = Arc::clone(&store);
        move || {
            store
                .read("alpha", |value| value == text.as_bytes())
                .unwrap_or(false)
        }
    };

    for round in ["first runner", "restarted runner"] {
        let (sender, values) = tokio::sync::watch::channel(values(&[("alpha", "one", LATER)]));
        let path = control.clone();
        let task = tokio::spawn(async move { link::hold(&path, values, |_| ()).await });
        eventually(round, holds("one")).await;
        sender.send_replace(self::values(&[("alpha", "two \"quoted\"\n", LATER)]));
        eventually("a change", holds("two \"quoted\"\n")).await;
        sender.send_replace(BTreeMap::new());
        eventually("a revoke", || store.read("alpha", |_| ()).is_err()).await;
        sender.send_replace(self::values(&[("alpha", "three", LATER)]));
        eventually("a new grant", holds("three")).await;

        task.abort();
        eventually("the end", || {
            store.values.read().expect("values").is_empty()
        })
        .await;
    }
}

#[tokio::test]
async fn the_link_ends_when_the_helper_is_gone_or_answers_wrongly() {
    let dir = tempfile::tempdir().expect("tempdir");
    let control = dir.path().join("values.sock");
    let hold = || async {
        let (_sender, values) = tokio::sync::watch::channel(BTreeMap::new());
        let held = link::hold(&control, values, |_| ());
        let ended = tokio::time::timeout(std::time::Duration::from_secs(5), held).await;
        ended
            .expect("it must not wait")
            .expect_err("an error")
            .to_string()
    };
    hold().await;

    let listener = std::os::unix::net::UnixListener::bind(&control).expect("bind");
    let answers = std::thread::spawn(move || {
        for answer in [&b"no\n"[..], server::TAKEN] {
            let (mut stream, _) = listener.accept().expect("accept");
            stream.read_exact(&mut [0; 3]).expect("message");
            stream.write_all(answer).expect("answer");
        }
    });
    assert!(hold().await.contains("bad answer"));
    assert!(hold().await.contains("closed its connection"));
    answers.join().expect("helper");
}

#[tokio::test]
async fn an_opened_file_is_reported_by_name_once_a_minute_to_each_runner() {
    let dir = tempfile::tempdir().expect("tempdir");
    let control = dir.path().join("values.sock");
    let listener = std::os::unix::net::UnixListener::bind(&control).expect("bind");
    let (store, fs) = share();
    store.forget();
    std::thread::spawn(move || {
        while let Ok((stream, _)) = listener.accept() {
            let _ = server::follow(&store, &stream);
        }
    });

    for _runner in 0..2 {
        let names = Arc::new(std::sync::Mutex::new(Vec::new()));
        let (seen, path) = (Arc::clone(&names), control.clone());
        let issued = [
            ("alpha", "canary-alpha", LATER),
            ("beta", "canary-beta", LATER),
        ];
        let (sender, values) = tokio::sync::watch::channel(values(&issued));
        let task = tokio::spawn(async move {
            let opened = |name: &str| seen.lock().expect("seen").push(name.to_owned());
            link::hold(&path, values, opened).await
        });
        eventually("the values", || fs.bytes(BETA, 0, 64).is_ok()).await;

        for inode in [ALPHA, ALPHA, BETA, ALPHA] {
            open(&fs, inode, libc::O_RDONLY).expect("open");
        }
        assert!(open(&fs, ALPHA, libc::O_WRONLY).is_err());
        eventually("both", || names.lock().expect("names").len() == 2).await;
        sender.send_replace(self::values(&[("alpha", "after", LATER)]));
        eventually("still linked", || {
            fs.bytes(ALPHA, 0, 64).is_ok_and(|v| v == b"after")
        })
        .await;

        assert_eq!(*names.lock().expect("names"), ["alpha", "beta"]);
        task.abort();
        eventually("the end", || fs.bytes(ALPHA, 0, 64).is_err()).await;
        assert!(open(&fs, ALPHA, libc::O_RDONLY).is_err());
    }
}

#[tokio::test]
async fn the_link_takes_reports_in_pieces_and_refuses_what_it_does_not_know() {
    let dir = tempfile::tempdir().expect("tempdir");
    let long = "read ".to_owned() + &"a".repeat(4096);
    let cases: [(&[&str], &str); 5] = [
        (&["ok\nre", "ad al", "pha\nread beta\n"], "closed"),
        (&["read alpha\nok\nread beta\n"], "closed"),
        (&["ok\nok\n"], "bad answer"),
        (&["ok\nwrite alpha\n"], "bad answer"),
        (&["ok\n", &long], "bad answer"),
    ];
    for (at, (parts, end)) in cases.into_iter().enumerate() {
        let control = dir.path().join(format!("{at}.sock"));
        let listener = tokio::net::UnixListener::bind(&control).expect("bind");
        let names = std::sync::Mutex::new(Vec::new());
        let (_sender, values) = tokio::sync::watch::channel(BTreeMap::new());
        let opened = |name: &str| names.lock().expect("names").push(name.to_owned());
        let helper = async {
            use tokio::io::{AsyncReadExt, AsyncWriteExt};
            let (mut stream, _) = listener.accept().await.expect("accept");
            stream.read_exact(&mut [0; 3]).await.expect("message");
            for part in parts {
                let _ = stream.write_all(part.as_bytes()).await;
                tokio::time::sleep(std::time::Duration::from_millis(20)).await;
            }
        };
        let both = async { tokio::join!(link::hold(&control, values, opened), helper) };
        let (held, ()) = tokio::time::timeout(std::time::Duration::from_secs(5), both)
            .await
            .expect("it must end");

        let err = held.expect_err("an end").to_string();
        assert!(err.contains(end), "case {at}: {err}");
        let expected: &[&str] = if end == "closed" {
            &["alpha", "beta"]
        } else {
            &[]
        };
        assert_eq!(*names.lock().expect("names"), expected, "case {at}");
    }
}
