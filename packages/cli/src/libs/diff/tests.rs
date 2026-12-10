use super::*;

#[test]
fn a_changed_line_shows_with_its_context() {
    let old = "a\nb\nc\nd\ne\nf\ng\nh\n";
    let new = "a\nb\nc\nd\nE\nf\ng\nh\n";

    let shown = unified(old, new, 2).expect("diff");

    assert_eq!(shown, "@@ -3,5 +3,5 @@\n c\n d\n-e\n+E\n f\n g\n");
}

#[test]
fn changes_far_apart_make_two_hunks() {
    let line = |n: usize| match n {
        2 => "two\n".to_string(),
        17 => "seventeen\n".to_string(),
        n => format!("{n}\n"),
    };
    let old: String = (0..20).map(|n| format!("{n}\n")).collect();
    let new: String = (0..20).map(line).collect();

    let shown = unified(&old, &new, 1).expect("diff");

    assert_eq!(shown.matches("@@").count(), 4);
    assert!(shown.contains("-2\n+two\n"));
    assert!(shown.contains("-17\n+seventeen\n"));
}

#[test]
fn a_created_file_is_all_added_and_a_deleted_one_all_gone() {
    let created = render(None, Some(b"one\ntwo\n"), false);
    let deleted = render(Some(b"one\n"), None, false);

    assert_eq!(
        created,
        "--- host\n+++ agent\n@@ -0,0 +1,2 @@\n+one\n+two\n"
    );
    assert_eq!(deleted, "--- host\n+++ agent\n@@ -1,1 +0,0 @@\n-one\n");
}

#[test]
fn binary_content_is_described_not_printed() {
    let shown = render(Some(b"\x00\x01"), Some(b"text"), true);

    assert_eq!(
        shown,
        "binary content: 2 bytes on the host, 4 bytes from the agent\n"
    );
    assert!(binary(&[0xff, 0xfe]));
    assert!(!binary("naïve".as_bytes()));
}

#[test]
fn a_cut_side_is_said_so() {
    let shown = render(Some(b"a\n"), Some(b"a\n"), true);

    assert!(shown.contains("(no change in the text)"));
    assert!(shown.ends_with("(only the first MiB of each side was read)\n"));
}
