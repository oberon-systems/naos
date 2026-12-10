use super::*;

#[test]
fn the_signature_matches_the_one_the_api_computes() {
    let body = br#"{"a":1}"#;
    let key = "k".repeat(64);
    let nonce = "ab".repeat(16);

    let signed = signature(
        &key,
        "post",
        "/api/v1/runs?limit=5",
        "1700000000",
        &nonce,
        body,
    );

    assert_eq!(
        signed,
        "cbe4e1ce074a1fde59ca6643046522ba5deedc23e5787a73b01b7292b489f029"
    );
    assert_eq!(
        signature(
            "0123abcd",
            "get",
            "/api/v1/auth/me",
            "1",
            &"0".repeat(32),
            b""
        ),
        "796eb0a890aa6ebd8d77bfc01bd4ca17e5b3d1b36de47fb8d0ad4d2e84e8f475"
    );
}

#[test]
fn every_request_carries_a_fresh_nonce() {
    let first = headers("cred", "key", "GET", "/api/v1/runs", b"", 10).expect("urandom");
    let second = headers("cred", "key", "GET", "/api/v1/runs", b"", 10).expect("urandom");

    let names: Vec<&str> = first.iter().map(|(name, _)| *name).collect();
    assert_eq!(
        names,
        ["x-credential", "x-timestamp", "x-nonce", "x-signature"]
    );
    assert_eq!(first[1].1, "10");
    assert_ne!(first[2].1, second[2].1);
    assert_eq!(first[2].1.len(), 32);
}
