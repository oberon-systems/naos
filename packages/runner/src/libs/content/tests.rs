use serde_json::json;

use super::*;

#[test]
fn an_ask_of_a_checkpoint_reads_its_copy_and_any_other_the_final_changes() {
    let dir = tempfile::tempdir().expect("tempdir");
    let vm = dir.path().join(format!("vm_{}", "a".repeat(32)));
    let paths = crate::libs::qemu::VmPaths::new(vm.clone());
    std::fs::create_dir_all(paths.checkpoint(2)).expect("mkdir");
    let meta = json!({"vm_id": format!("vm_{}", "a".repeat(32)), "run_id": "run_alpha",
        "image_id": "img_a", "digest": "sha256:a", "workspace": "/srv/alpha"});
    std::fs::write(paths.meta(), meta.to_string()).expect("meta");
    let entry =
        |path: &str| json!({"entries": [{"path": path, "change": "created", "kind": "dir"}]});
    std::fs::write(paths.checkpoint_diff(2), entry("early").to_string()).expect("checkpoint");

    assert!(locate(dir.path(), "run_alpha", None).is_err());
    let early = locate(dir.path(), "run_alpha", Some(2)).expect("checkpoint");
    std::fs::write(paths.diff(), entry("late").to_string()).expect("final");
    let late = locate(dir.path(), "run_alpha", None).expect("final");

    assert_eq!(early.upper, paths.checkpoint_upper(2));
    assert_eq!(early.diff.entries[0].path, "early");
    assert_eq!(early.workspace, Some(PathBuf::from("/srv/alpha")));
    assert_eq!(late.upper, paths.upper());
    assert_eq!(late.diff.entries[0].path, "late");
    assert!(locate(dir.path(), "run_alpha", Some(3)).is_err());
}
