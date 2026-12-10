use std::collections::BTreeSet;

use serde_json::{json, Value};
use wiremock::matchers::{body_json, method, path};
use wiremock::{Mock, MockServer, ResponseTemplate};

use super::pick::{complete, Picker, Step};
use super::*;
use crate::libs::api::models::{Conflict, Entry};
use crate::libs::testing::{api_at, SignedBy, KEY};

fn entry(path: &str, change: &str, kind: &str) -> Entry {
    Entry {
        path: path.into(),
        change: change.into(),
        kind: kind.into(),
        from: None,
        size: None,
        reason: None,
        sensitive: false,
        skipped_before: false,
    }
}

fn entries() -> Vec<Entry> {
    vec![
        entry("src/app.py", "modified", "file"),
        Entry {
            sensitive: true,
            ..entry(".env.example", "created", "file")
        },
        entry("docs", "created", "dir"),
        entry("docs/guide.md", "created", "file"),
        Entry {
            skipped_before: true,
            ..entry("notes.txt", "modified", "file")
        },
        Entry {
            reason: Some("a device node".into()),
            ..entry("dev/null", "rejected", "other")
        },
    ]
}

fn chosen(paths: &[&str]) -> BTreeSet<String> {
    paths.iter().map(|path| (*path).to_string()).collect()
}

#[test]
fn what_waits_for_a_person_starts_unselected() {
    let picker = Picker::new(entries(), Vec::new());

    assert_eq!(
        picker.selected,
        chosen(&["docs", "docs/guide.md", "src/app.py"])
    );
    let table = picker.table();
    assert!(table.contains("  [ ]    1  created   .env.example  (sensitive)"));
    assert!(table.contains("  [ ]    4  modified  notes.txt  (left out before)"));
    assert!(table.contains("  [x]    2  created   docs/"));
    assert!(table.contains("rejected  dev/null  (a device node)"));
}

#[test]
fn a_selected_path_brings_its_created_parent_and_a_deleted_dir_what_left_it() {
    let mut moved = entry("old/kept.txt", "renamed", "file");
    moved.from = Some("gone/kept.txt".into());
    let listed = vec![
        entry("docs", "created", "dir"),
        entry("docs/api", "created", "dir"),
        entry("docs/api/index.md", "created", "file"),
        entry("gone", "deleted", "dir"),
        entry("gone/a.txt", "deleted", "file"),
        moved,
    ];

    assert_eq!(
        complete(&listed, &chosen(&["docs/api/index.md"])),
        chosen(&["docs", "docs/api", "docs/api/index.md"])
    );
    assert_eq!(
        complete(&listed, &chosen(&["gone"])),
        chosen(&["gone", "gone/a.txt", "old/kept.txt"])
    );
}

#[test]
fn the_picker_toggles_ranges_and_merges_with_what_is_needed() {
    let mut picker = Picker::new(entries(), Vec::new());

    assert!(matches!(picker.step("n"), Step::Show(_)));
    assert!(matches!(picker.step("0 3-4"), Step::Show(_)));
    let Step::Merge(body, added) = picker.step("m") else {
        panic!("no merge");
    };

    assert_eq!(
        body,
        json!({"paths": ["docs", "docs/guide.md", "notes.txt", "src/app.py"], "resolutions": {}})
    );
    assert_eq!(added, ["docs"]);
    assert_eq!(picker.step("d 3"), Step::Diff(3));
    assert!(matches!(picker.step("d 2"), Step::Show(text) if text.contains("no content")));
    assert!(matches!(picker.step("5"), Step::Show(text) if text.contains("not a mergeable")));
    assert_eq!(picker.step("x"), Step::Reject);
    assert_eq!(picker.step("q"), Step::Quit);
}

#[test]
fn a_selected_conflict_needs_a_resolution_before_the_merge() {
    let conflicts = vec![Conflict {
        path: "src/app.py".into(),
        reason: "the host changed".into(),
    }];
    let mut picker = Picker::new(entries(), conflicts);

    assert!(matches!(picker.step("m"), Step::Show(text) if text.contains("src/app.py")));
    assert!(
        matches!(picker.step("r 0 overwrite"), Step::Show(text) if text.contains("not one of"))
    );
    assert!(matches!(picker.step("r 3 take"), Step::Show(text) if text.contains("no conflict")));
    picker.step("r 0 export");
    let Step::Merge(body, _) = picker.step("m") else {
        panic!("no merge");
    };

    assert_eq!(body["resolutions"], json!({"src/app.py": "export"}));
}

fn merge_row(entries_json: Value) -> Value {
    json!({"run_id": "run_a", "entries": entries_json, "decision": null, "conflicts": null,
           "report": null, "updated_at": 1})
}

fn listed() -> Value {
    json!([
        {"path": "src/app.py", "change": "modified", "kind": "file"},
        {"path": "docs", "change": "created", "kind": "dir"},
        {"path": "docs/guide.md", "change": "created", "kind": "file"}
    ])
}

#[tokio::test]
async fn a_final_merge_posts_the_chosen_paths_and_waits_for_the_report() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path("/api/v1/runs/run_a"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({
            "id": "run_a", "seq": 1, "status": "WAITING_MERGE", "created_at": 1
        })))
        .mount(&server)
        .await;
    Mock::given(method("GET"))
        .and(path("/api/v1/runs/run_a/merge"))
        .respond_with(ResponseTemplate::new(200).set_body_json(merge_row(listed())))
        .up_to_n_times(1)
        .mount(&server)
        .await;
    Mock::given(method("POST"))
        .and(path("/api/v1/runs/run_a/merge"))
        .and(SignedBy(KEY))
        .and(body_json(
            json!({"paths": ["docs", "docs/guide.md"], "resolutions": {}}),
        ))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({})))
        .expect(1)
        .mount(&server)
        .await;
    let mut decided = merge_row(listed());
    decided["decision"] = json!({"paths": ["docs", "docs/guide.md"], "resolutions": {}});
    Mock::given(method("GET"))
        .and(path("/api/v1/runs/run_a/merge"))
        .respond_with(ResponseTemplate::new(200).set_body_json(decided))
        .up_to_n_times(2)
        .mount(&server)
        .await;
    let mut applied = merge_row(listed());
    applied["report"] = json!({"applied": ["docs", "docs/guide.md"], "skipped": ["src/app.py"],
                                "exported": [], "backed_up": []});
    Mock::given(method("GET"))
        .and(path("/api/v1/runs/run_a/merge"))
        .respond_with(ResponseTemplate::new(200).set_body_json(applied))
        .mount(&server)
        .await;
    let (_dir, mut api) = api_at(&server.uri(), 3600);
    let choice = Choice {
        paths: vec!["docs/guide.md".into()],
        ..Choice::default()
    };

    final_merge(&mut api, "run_a", &choice)
        .await
        .expect("merge");
}

#[tokio::test]
async fn a_final_merge_of_a_running_run_points_at_a_checkpoint() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path("/api/v1/runs/run_a"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({
            "id": "run_a", "seq": 1, "status": "STARTED", "created_at": 1
        })))
        .mount(&server)
        .await;
    let (_dir, mut api) = api_at(&server.uri(), 3600);

    let outcome = final_merge(
        &mut api,
        "run_a",
        &Choice {
            all: true,
            ..Choice::default()
        },
    )
    .await;

    assert!(outcome
        .expect_err("running")
        .to_string()
        .contains("merge --now"));
}

fn checkpoint(status: &str) -> Value {
    json!({"run_id": "run_a", "seq": 2, "status": status, "entries": null, "decision": null,
           "conflicts": null, "report": null, "reason": null, "created_at": 1, "updated_at": 1})
}

#[tokio::test]
async fn merge_now_takes_a_checkpoint_waits_for_its_diff_and_decides_it() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path("/api/v1/runs/run_a/checkpoints"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!([
            {"run_id": "run_a", "seq": 1, "status": "applied"}
        ])))
        .mount(&server)
        .await;
    Mock::given(method("POST"))
        .and(path("/api/v1/runs/run_a/checkpoints"))
        .and(SignedBy(KEY))
        .respond_with(ResponseTemplate::new(201).set_body_json(checkpoint("requested")))
        .expect(1)
        .mount(&server)
        .await;
    Mock::given(method("GET"))
        .and(path("/api/v1/runs/run_a/checkpoints/2"))
        .respond_with(ResponseTemplate::new(200).set_body_json(checkpoint("collecting")))
        .up_to_n_times(2)
        .mount(&server)
        .await;
    let mut waiting = checkpoint("waiting");
    waiting["entries"] = listed();
    Mock::given(method("GET"))
        .and(path("/api/v1/runs/run_a/checkpoints/2"))
        .respond_with(ResponseTemplate::new(200).set_body_json(waiting))
        .up_to_n_times(1)
        .mount(&server)
        .await;
    Mock::given(method("POST"))
        .and(path("/api/v1/runs/run_a/checkpoints/2/merge"))
        .and(body_json(
            json!({"paths": ["docs", "docs/guide.md", "src/app.py"], "resolutions": {}}),
        ))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({})))
        .expect(1)
        .mount(&server)
        .await;
    let mut applied = checkpoint("applied");
    applied["report"] = json!({"applied": ["docs", "docs/guide.md", "src/app.py"]});
    Mock::given(method("GET"))
        .and(path("/api/v1/runs/run_a/checkpoints/2"))
        .respond_with(ResponseTemplate::new(200).set_body_json(applied))
        .mount(&server)
        .await;
    let (_dir, mut api) = api_at(&server.uri(), 3600);

    checkpoint_merge(
        &mut api,
        "run_a",
        &Choice {
            all: true,
            ..Choice::default()
        },
    )
    .await
    .expect("checkpoint");
}

#[tokio::test]
async fn merge_now_reuses_the_open_checkpoint_and_can_reject_it() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path("/api/v1/runs/run_a/checkpoints"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!([
            {"run_id": "run_a", "seq": 2, "status": "waiting"}
        ])))
        .mount(&server)
        .await;
    let mut waiting = checkpoint("waiting");
    waiting["entries"] = listed();
    Mock::given(method("GET"))
        .and(path("/api/v1/runs/run_a/checkpoints/2"))
        .respond_with(ResponseTemplate::new(200).set_body_json(waiting))
        .up_to_n_times(1)
        .mount(&server)
        .await;
    Mock::given(method("POST"))
        .and(path("/api/v1/runs/run_a/checkpoints/2/reject"))
        .respond_with(ResponseTemplate::new(200).set_body_json(checkpoint("rejected")))
        .expect(1)
        .mount(&server)
        .await;
    Mock::given(method("GET"))
        .and(path("/api/v1/runs/run_a/checkpoints/2"))
        .respond_with(ResponseTemplate::new(200).set_body_json(checkpoint("rejected")))
        .mount(&server)
        .await;
    Mock::given(method("POST"))
        .and(path("/api/v1/runs/run_a/checkpoints"))
        .respond_with(ResponseTemplate::new(500))
        .expect(0)
        .mount(&server)
        .await;
    let (_dir, mut api) = api_at(&server.uri(), 3600);

    checkpoint_merge(
        &mut api,
        "run_a",
        &Choice {
            reject: true,
            ..Choice::default()
        },
    )
    .await
    .expect("reject");
}

#[tokio::test]
async fn conflicts_after_a_decision_from_flags_end_with_how_to_resolve_them() {
    let server = MockServer::start().await;
    let mut waiting = checkpoint("waiting");
    waiting["entries"] = listed();
    Mock::given(method("GET"))
        .and(path("/api/v1/runs/run_a/checkpoints/2"))
        .respond_with(ResponseTemplate::new(200).set_body_json(waiting.clone()))
        .up_to_n_times(1)
        .mount(&server)
        .await;
    Mock::given(method("POST"))
        .and(path("/api/v1/runs/run_a/checkpoints/2/merge"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({})))
        .expect(1)
        .mount(&server)
        .await;
    waiting["conflicts"] = json!([{"path": "src/app.py", "reason": "the host changed"}]);
    Mock::given(method("GET"))
        .and(path("/api/v1/runs/run_a/checkpoints/2"))
        .respond_with(ResponseTemplate::new(200).set_body_json(waiting))
        .mount(&server)
        .await;
    let (_dir, mut api) = api_at(&server.uri(), 3600);

    let outcome = review(
        &mut api,
        Target::Checkpoint(2),
        "run_a",
        &Choice {
            all: true,
            ..Choice::default()
        },
    )
    .await;

    assert!(outcome
        .expect_err("conflicts")
        .to_string()
        .contains("--resolve"));
}
