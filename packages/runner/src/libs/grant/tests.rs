use super::*;

fn held(once: bool, until: Option<u64>) -> Held {
    Held::of(Some("grant_a".into()), Some(once), until).expect("held")
}

#[test]
fn a_once_grant_admits_only_the_call_charged_to_it() {
    assert!(held(true, None).admits(Some("grant_a")));
    assert!(!held(true, None).admits(None));
    assert!(!held(true, None).admits(Some("grant_b")));
    assert!(held(false, None).admits(None));
}

#[test]
fn a_timed_grant_lapses_at_its_end() {
    assert!(!held(false, Some(1)).admits(None));
    assert!(held(false, Some(u64::MAX)).admits(None));
    assert!(Held::of(None, Some(true), None).is_none());
}
