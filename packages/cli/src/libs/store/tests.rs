use std::fs;
use std::os::unix::fs::PermissionsExt;

use super::*;

fn session() -> Session {
    Session {
        api: "https://naos.example.com".into(),
        user: "alpha".into(),
        credential: "k1.usr_a.0.10.1.ff".into(),
        key: "beef".into(),
        expires_at: 10,
    }
}

#[test]
fn a_saved_session_is_readable_by_its_owner_only() {
    let dir = tempfile::tempdir().expect("tempdir");
    let store = Store::at(dir.path().join("naos-cli"));

    store.save(&session()).expect("save");

    let mode = fs::metadata(store.path())
        .expect("meta")
        .permissions()
        .mode();
    assert_eq!(mode & 0o777, 0o600);
    let dir_mode = fs::metadata(dir.path().join("naos-cli"))
        .expect("meta")
        .permissions()
        .mode();
    assert_eq!(dir_mode & 0o777, 0o700);
    assert_eq!(store.load().expect("load"), Some(session()));
}

#[test]
fn a_session_others_can_read_is_refused() {
    let dir = tempfile::tempdir().expect("tempdir");
    let store = Store::at(dir.path());
    store.save(&session()).expect("save");
    fs::set_permissions(store.path(), fs::Permissions::from_mode(0o644)).expect("chmod");

    assert!(matches!(store.load(), Err(CliError::State(_))));
}

#[test]
fn no_file_is_no_session_and_removing_twice_is_fine() {
    let dir = tempfile::tempdir().expect("tempdir");
    let store = Store::at(dir.path());

    assert_eq!(store.load().expect("load"), None);
    store.save(&session()).expect("save");
    store.remove().expect("remove");
    store.remove().expect("remove again");
    assert_eq!(store.load().expect("load"), None);
}
