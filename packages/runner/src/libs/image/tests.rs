use std::collections::HashSet;
use std::io::Read;
use std::os::unix::fs::symlink;

use tempfile::TempDir;
use wiremock::matchers::{method, path};
use wiremock::{Mock, MockServer, ResponseTemplate};

use super::*;
use crate::libs::testing::{digest_of, FakeSource};

const IMAGE: &[u8] = b"qcow2-alpha";
const URL: &str = "https://images.example.com/naos-agents-1.0.0.qcow2";

fn cache(dir: &TempDir, limit: u64) -> ImageCache {
    fs::create_dir(dir.path().join("images")).expect("mkdir");
    cache_in(dir, limit)
}

/// Another cache over the same directory, as a restarted runner opens it.
fn cache_in(dir: &TempDir, limit: u64) -> ImageCache {
    ImageCache::new(dir.path().join("images"), limit)
}

fn entries(dir: &TempDir) -> Vec<String> {
    let mut names: Vec<String> = fs::read_dir(dir.path().join("images"))
        .expect("read dir")
        .map(|entry| {
            entry
                .expect("entry")
                .file_name()
                .to_string_lossy()
                .into_owned()
        })
        .collect();
    names.sort();
    names
}

#[tokio::test]
async fn fetch_stores_a_verified_read_only_image() {
    let dir = tempfile::tempdir().expect("tempdir");
    let cache = cache(&dir, 1024);
    let digest = digest_of(IMAGE);
    let source = FakeSource::new(IMAGE);

    cache.fetch(&source, URL, &digest).await.expect("fetched");
    cache.fetch(&source, URL, &digest).await.expect("cached");

    assert_eq!(source.calls(), 1);
    let path = cache.path(&digest).expect("path");
    assert_eq!(fs::read(&path).expect("read"), IMAGE);
    assert_eq!(fs::metadata(&path).expect("meta").mode() & 0o777, 0o444);
    let mut verified = cache.open_cached(&digest).expect("verified");
    let mut body = Vec::new();
    verified.read_to_end(&mut body).expect("read");
}

#[tokio::test]
async fn a_file_the_cache_did_not_download_is_replaced() {
    let dir = tempfile::tempdir().expect("tempdir");
    let cache = cache(&dir, 1024);
    let digest = digest_of(IMAGE);
    let path = cache.path(&digest).expect("path");
    fs::write(&path, IMAGE).expect("plant");
    let source = FakeSource::new(IMAGE);

    cache.fetch(&source, URL, &digest).await.expect("fetched");

    assert_eq!(source.calls(), 1);
    assert_eq!(fs::metadata(&path).expect("meta").mode() & 0o777, 0o444);
}

#[tokio::test]
async fn a_restart_keeps_the_images_that_still_match_and_drops_the_rest() {
    let dir = tempfile::tempdir().expect("tempdir");
    let cache = cache(&dir, 1024);
    let kept = digest_of(IMAGE);
    let broken = digest_of(b"qcow2-beta");
    cache
        .fetch(&FakeSource::new(IMAGE), URL, &kept)
        .await
        .expect("fetched");
    cache
        .fetch(&FakeSource::new(b"qcow2-beta"), URL, &broken)
        .await
        .expect("fetched");
    let path = cache.path(&broken).expect("path");
    fs::set_permissions(&path, fs::Permissions::from_mode(0o600)).expect("chmod");
    fs::write(&path, b"qcow2-gamma").expect("rewrite");
    fs::set_permissions(&path, fs::Permissions::from_mode(0o444)).expect("chmod");
    fs::write(dir.path().join("images/.fetch-alpha.part"), b"half").expect("part");
    fs::write(dir.path().join("images/notes.txt"), b"alpha").expect("stray");

    let restarted = cache_in(&dir, 1024);
    restarted.adopt().expect("adopted");

    assert_eq!(entries(&dir), vec![format!("sha256-{}.qcow2", &kept[7..])]);
    let source = FakeSource::new(IMAGE);
    restarted.fetch(&source, URL, &kept).await.expect("cached");
    assert_eq!(source.calls(), 0);
}

#[tokio::test]
async fn an_image_the_api_no_longer_lists_is_dropped() {
    let dir = tempfile::tempdir().expect("tempdir");
    let cache = cache(&dir, 1024);
    let listed = digest_of(IMAGE);
    let gone = digest_of(b"qcow2-beta");
    for (digest, body) in [(&listed, IMAGE), (&gone, b"qcow2-beta".as_slice())] {
        cache
            .fetch(&FakeSource::new(body), URL, digest)
            .await
            .expect("fetched");
    }

    cache
        .keep_only(&HashSet::from([listed.clone()]))
        .expect("kept");

    assert_eq!(
        entries(&dir),
        vec![format!("sha256-{}.qcow2", &listed[7..])]
    );
    let source = FakeSource::new(b"qcow2-beta");
    cache.fetch(&source, URL, &gone).await.expect("fetched");
    assert_eq!(source.calls(), 1);
}

#[tokio::test]
async fn mismatched_download_is_discarded() {
    let dir = tempfile::tempdir().expect("tempdir");
    let cache = cache(&dir, 1024);
    let digest = digest_of(b"something else");

    let outcome = cache.fetch(&FakeSource::new(IMAGE), URL, &digest).await;

    assert!(matches!(outcome, Err(AgentError::Image(_))));
    assert!(entries(&dir).is_empty());
}

#[tokio::test]
async fn oversized_download_is_discarded() {
    let dir = tempfile::tempdir().expect("tempdir");
    let cache = cache(&dir, 4);

    let outcome = cache
        .fetch(&FakeSource::new(IMAGE), URL, &digest_of(IMAGE))
        .await;

    assert!(outcome.is_err());
    assert!(entries(&dir).is_empty());
}

#[tokio::test]
async fn a_start_opens_the_downloaded_image_without_hashing_it_again() {
    let dir = tempfile::tempdir().expect("tempdir");
    let cache = cache(&dir, 1024);
    let digest = digest_of(IMAGE);
    cache
        .fetch(&FakeSource::new(IMAGE), URL, &digest)
        .await
        .expect("fetched");
    let path = cache.path(&digest).expect("path");
    fs::set_permissions(&path, fs::Permissions::from_mode(0o600)).expect("chmod");
    fs::write(&path, b"qcow2-beta").expect("rewrite");
    fs::set_permissions(&path, fs::Permissions::from_mode(0o444)).expect("chmod");

    let mut opened = cache.open_cached(&digest).expect("opened");
    let mut body = Vec::new();
    opened.read_to_end(&mut body).expect("read");
    assert_eq!(body, b"qcow2-beta");
}

#[test]
fn symlinked_or_shared_images_are_refused() {
    let dir = tempfile::tempdir().expect("tempdir");
    let cache = cache(&dir, 1024);
    let digest = digest_of(IMAGE);
    let real = dir.path().join("real.qcow2");
    fs::write(&real, IMAGE).expect("write");
    symlink(&real, cache.path(&digest).expect("path")).expect("symlink");

    assert!(matches!(
        cache.open_cached(&digest),
        Err(AgentError::Image(_))
    ));

    fs::remove_file(cache.path(&digest).expect("path")).expect("unlink");
    fs::copy(&real, cache.path(&digest).expect("path")).expect("copy");
    fs::set_permissions(
        cache.path(&digest).expect("path"),
        fs::Permissions::from_mode(0o666),
    )
    .expect("chmod");

    assert!(matches!(
        cache.open_cached(&digest),
        Err(AgentError::Image(_))
    ));
}

#[test]
fn names_that_are_not_digests_are_refused() {
    let dir = tempfile::tempdir().expect("tempdir");
    let cache = cache(&dir, 1024);

    for bad in ["sha256:../../etc/passwd", "md5:abc", "sha256:ABC"] {
        assert!(
            matches!(cache.path(bad), Err(AgentError::Image(_))),
            "{bad}"
        );
    }
}

#[tokio::test]
async fn http_source_follows_redirects_without_credentials() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path("/releases/naos-agents.qcow2"))
        .respond_with(
            ResponseTemplate::new(302)
                .insert_header("location", format!("{}/objects/blob", server.uri())),
        )
        .expect(1)
        .mount(&server)
        .await;
    Mock::given(method("GET"))
        .and(path("/objects/blob"))
        .respond_with(ResponseTemplate::new(200).set_body_bytes(IMAGE.to_vec()))
        .expect(1)
        .mount(&server)
        .await;
    let url = format!("{}/releases/naos-agents.qcow2", server.uri());
    let mut sink = Vec::new();

    let written = HttpImages::trusting_loopback()
        .expect("client")
        .fetch(&url, &mut sink, 1024)
        .await
        .expect("downloaded");

    assert_eq!(written, IMAGE.len() as u64);
    assert_eq!(sink, IMAGE);
    let requests = server.received_requests().await.expect("recorded");
    assert!(requests
        .iter()
        .all(|request| !request.headers.contains_key("authorization")));
}

#[tokio::test]
async fn http_source_enforces_the_limit_and_status() {
    let server = MockServer::start().await;
    Mock::given(path("/large"))
        .respond_with(ResponseTemplate::new(200).set_body_bytes(vec![0u8; 64]))
        .mount(&server)
        .await;
    Mock::given(path("/missing"))
        .respond_with(ResponseTemplate::new(404))
        .mount(&server)
        .await;
    let images = HttpImages::trusting_loopback().expect("client");

    let oversized = images
        .fetch(&format!("{}/large", server.uri()), &mut Vec::new(), 16)
        .await;
    let missing = images
        .fetch(&format!("{}/missing", server.uri()), &mut Vec::new(), 1024)
        .await;

    assert!(matches!(oversized, Err(AgentError::Image(_))));
    assert!(matches!(missing, Err(AgentError::Image(message)) if !message.contains("404")));
}

#[tokio::test]
async fn the_runner_downloads_from_public_https_only() {
    let server = MockServer::start().await;
    Mock::given(path("/image"))
        .respond_with(ResponseTemplate::new(200).set_body_bytes(IMAGE.to_vec()))
        .expect(0)
        .mount(&server)
        .await;
    let images = HttpImages::new().expect("client");

    let local = images
        .fetch(&format!("{}/image", server.uri()), &mut Vec::new(), 1024)
        .await;

    assert!(matches!(local, Err(AgentError::Image(_))));
    for (url, ok) in [
        ("https://images.example.com/a", true),
        ("https://192.0.2.1/a", false),
        ("https://127.0.0.1/a", false),
        ("https://[::1]/a", false),
        ("https://169.254.169.254/a", false),
        ("http://images.example.com/a", false),
        ("https://203.0.113.10/a", true),
    ] {
        assert_eq!(reachable(&Url::parse(url).expect("url")), ok, "{url}");
    }
}
