import re

from conftest import log_in
from fastapi.testclient import TestClient
from stub_api import ACCOUNT_WRITES, ADMINS, GROUPS, PEOPLE, USERS

HX = {"HX-Request": "true"}
ADMIN = PEOPLE["admin"]["id"]
BETA = PEOPLE["beta"]["id"]
GAMMA = PEOPLE["gamma"]["id"]
BUILDERS = GROUPS[1]["id"]


def _rows(body: str, table: str) -> list[str]:
    table_body = body.split(f'class="table {table}"', 1)[1].split("<tbody>", 1)[1]
    tbody = table_body.split("</tbody>", 1)[0]
    rows = [row.split(">", 1)[1] for row in tbody.split("<tr")[1:]]
    return [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", row)).strip() for row in rows]


def test_the_nav_offers_users_only_to_whom_may_manage_them(
    client: TestClient, anonymous: TestClient
) -> None:
    log_in(anonymous, "beta")

    assert 'href="/users">Users</a>' in client.get("/runs").text
    assert 'href="/users">Users</a>' not in anonymous.get("/runs").text


def test_the_users_page_counts_and_states_every_user(client: TestClient) -> None:
    body = client.get("/users").text
    rows = _rows(body, "users-table")

    assert "3 users · 3 groups · 1 must change the password" in body
    assert "2 enabled · 1 disabled" in body
    assert rows[0].startswith(
        "admin usr_4e1f09 ACTIVE can log in admins builtin · every feature all"
    )
    assert "DISABLED since 2d ago operators 1 group runs.start runs.operate runs.merge" in rows[1]
    assert "none while disabled" in rows[1]
    assert "MUST CHANGE temporary password no group" in rows[2]
    assert "reads only" in rows[2]


def test_no_one_is_offered_to_disable_or_delete_their_own_account(client: TestClient) -> None:
    body = client.get("/users").text

    assert f'href="/users/{ADMIN}/rename"' in body
    assert f'href="/users/{ADMIN}/disable"' not in body
    assert f'href="/users/{ADMIN}/delete"' not in body
    assert f'href="/users/{GAMMA}/disable"' in body
    assert f'action="/users/{BETA}/enable"' in body


def test_the_filters_and_the_search_narrow_the_users(client: TestClient) -> None:
    disabled = _rows(client.get("/users?state=disabled").text, "users-table")
    searched = _rows(client.get("/users?q=operat").text, "users-table")
    alone = _rows(client.get("/users?state=no_group").text, "users-table")

    assert [row.split()[0] for row in disabled] == ["beta"]
    assert [row.split()[0] for row in searched] == ["beta"]
    assert [row.split()[0] for row in alone] == ["gamma"]


def test_a_new_user_is_created_with_a_temporary_password(client: TestClient) -> None:
    dialog = client.get("/users/_new", headers=HX).text
    answer = client.post(
        "/users/_new", data={"name": "delta", "password": "delta-temp-0001"}, headers=HX
    )

    assert "The password given is temporary" in dialog
    assert 'type="password"' in dialog
    assert answer.headers["hx-redirect"] == "/users"
    assert ACCOUNT_WRITES == [("create_user", "", {"name": "delta", "password": "delta-temp-0001"})]
    assert USERS[-1]["name"] == "delta"


def test_a_taken_name_is_said_and_the_password_is_not_sent_back(client: TestClient) -> None:
    answer = client.post(
        "/users/_new", data={"name": "beta", "password": "delta-temp-0001"}, headers=HX
    )

    assert "another user already has this name" in answer.text
    assert 'value="beta"' in answer.text
    assert "delta-temp-0001" not in answer.text


def test_a_user_is_renamed_and_keeps_the_id(client: TestClient) -> None:
    dialog = client.get(f"/users/{GAMMA}/rename", headers=HX).text
    answer = client.post(f"/users/{GAMMA}/rename", data={"name": "gamma-ops"}, headers=HX)

    assert "Rename gamma" in dialog
    assert 'value="gamma"' in dialog
    assert answer.headers["hx-redirect"] == "/users"
    assert ACCOUNT_WRITES == [("rename_user", GAMMA, {"name": "gamma-ops"})]


def test_a_reset_password_is_temporary(client: TestClient) -> None:
    dialog = client.get(f"/users/{BETA}/password", headers=HX).text
    client.post(f"/users/{BETA}/password", data={"password": "beta-temp-00001"}, headers=HX)

    assert "Reset the password of beta" in dialog
    assert "Every session of beta ends now" in dialog
    assert ACCOUNT_WRITES == [("reset_password", BETA, {"password": "beta-temp-00001"})]


def test_disable_asks_first_and_enable_goes_at_once(client: TestClient) -> None:
    confirm = client.get(f"/users/{GAMMA}/disable", headers=HX).text
    disabled = client.post(f"/users/{GAMMA}/disable", headers=HX)
    enabled = client.post(f"/users/{BETA}/enable", headers=HX)

    assert "Disable gamma?" in confirm
    assert "Every session of gamma ends now" in confirm
    assert disabled.headers["hx-redirect"] == enabled.headers["hx-redirect"] == "/users"
    assert ACCOUNT_WRITES == [("disable", GAMMA, {}), ("enable", BETA, {})]


def test_the_api_refusal_is_said_in_the_confirm(client: TestClient) -> None:
    answer = client.post(f"/users/{ADMIN}/delete", headers=HX).text

    assert "admin cannot be deleted" in answer
    assert "admins must keep one enabled member" in answer
    assert ">OK<" in answer


def test_the_groups_page_lists_kinds_members_and_features(client: TestClient) -> None:
    body = client.get("/groups").text
    rows = _rows(body, "groups-table")

    assert "3 groups · 2 users in a group · admins holds every feature" in body
    assert rows[0].startswith("admins grp_4e1f09 BUILTIN cannot be changed or deleted admin")
    assert "EMPTY no members yet no members" in rows[1]
    assert "runs.start images.write 2 features" in rows[1]
    assert "beta 1 member · 1 disabled" in rows[2]
    assert rows[0].endswith("View")


def test_the_group_filters_read_the_features(client: TestClient) -> None:
    admin = _rows(client.get("/groups?state=admin").text, "groups-table")
    runs = _rows(client.get("/groups?state=runs").text, "groups-table")

    assert [row.split()[0] for row in admin] == ["admins"]
    assert [row.split()[0] for row in runs] == ["admins", "builders", "operators"]


def test_a_new_group_is_created_with_its_features(client: TestClient) -> None:
    dialog = client.get("/groups/_new", headers=HX).text
    answer = client.post(
        "/groups/_new",
        data={"name": "auditors", "feature": ["runs.merge", "bogus.feature"]},
        headers=HX,
    )

    assert dialog.count('type="checkbox"') == 10
    assert "group-members" not in dialog
    assert answer.headers["hx-redirect"] == "/groups/grp_" + "e" * 32
    assert ACCOUNT_WRITES == [
        ("create_group", "", {"name": "auditors", "features": ["runs.merge"]})
    ]


def test_a_group_form_shows_what_it_grants_and_who_it_holds(client: TestClient) -> None:
    body = client.get(f"/groups/{BUILDERS}", headers=HX).text

    assert "Edit builders" in body
    assert re.search(r'value="runs.start"\s+checked', body)
    assert not re.search(r'value="runs.merge"\s+checked', body)
    assert 'option value="' + ADMIN + '">admin<' in body
    assert "Delete group" in body


def test_admins_is_shown_and_never_offered_to_change(client: TestClient) -> None:
    body = client.get(f"/groups/{ADMINS}", headers=HX).text

    assert body.count("disabled>") >= 10
    assert "readonly" in body
    assert "Delete group" not in body
    assert 'type="submit"' not in body


def test_a_group_change_sends_the_name_and_the_features(client: TestClient) -> None:
    answer = client.post(
        f"/groups/{BUILDERS}",
        data={"name": "builders", "feature": ["images.write", "runs.merge"]},
        headers=HX,
    )

    assert answer.headers["hx-redirect"] == "/groups"
    assert ACCOUNT_WRITES == [
        ("change_group", BUILDERS, {"name": "builders", "features": ["images.write", "runs.merge"]})
    ]


def test_a_member_is_added_and_removed_at_once(client: TestClient) -> None:
    added = client.post(
        f"/groups/{BUILDERS}/members", data={"act": "add", "user_id": GAMMA}, headers=HX
    ).text
    removed = client.post(
        f"/groups/{BUILDERS}/members", data={"act": "remove", "user_id": GAMMA}, headers=HX
    ).text

    assert added.startswith('<div class="field" id="group-members">')
    assert "Remove gamma" in added
    assert "Remove gamma" not in removed
    assert [write[0] for write in ACCOUNT_WRITES] == ["add_member", "remove_member"]


def test_the_last_admin_stays_in_admins(client: TestClient) -> None:
    body = client.post(
        f"/groups/{ADMINS}/members", data={"act": "remove", "user_id": ADMIN}, headers=HX
    ).text

    assert "admins must keep one enabled member" in body
    assert "Remove admin" in body


def test_a_group_is_deleted_after_a_confirm(client: TestClient) -> None:
    confirm = client.get(f"/groups/{BUILDERS}/delete", headers=HX).text
    answer = client.post(f"/groups/{BUILDERS}/delete", headers=HX)

    assert "Delete builders?" in confirm
    assert answer.headers["hx-redirect"] == "/groups"
    assert [group["name"] for group in GROUPS] == ["admins", "operators"]


def test_an_overlay_opened_by_address_draws_the_page_under_it(client: TestClient) -> None:
    body = client.get(f"/users/{GAMMA}/rename").text

    assert "<!DOCTYPE html>" in body
    assert 'class="table users-table"' in body
    assert "Rename gamma" in body
