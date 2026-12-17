import html
import json
import re
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from stub_api import MCPPOL, MNTPOL, MODELPOL, NETPOL, POLICIES, SHELLPOL, WRITES, policy_row

from naos_web.client import detail_of, refusal_of
from naos_web.policies import from_document, policy_rows
from naos_web.refusals import REFUSALS

HX = {"HX-Request": "true"}
ROW = '<tr class="runs-table__row"'


def flat(body: str) -> str:
    return re.sub(r"\s+", " ", body)


@pytest.fixture(autouse=True)
def writes() -> Iterator[list[Any]]:
    WRITES.clear()
    yield WRITES
    WRITES.clear()


def test_the_nav_places_policies_between_sandboxes_and_mcp(client: TestClient) -> None:
    body = client.get("/policies").text

    assert re.findall(r'class="nav__item[^"]*"\s+href="(/[a-z]+)"', body)[-7:] == [
        "/profiles",
        "/sandboxes",
        "/policies",
        "/mcp",
        "/secrets",
        "/audit",
        "/users",
    ]


def test_the_tiles_count_each_kind(client: TestClient) -> None:
    body = client.get("/policies", params={"kind": "shell"}).text

    assert re.findall(r'class="tile__number">([^<]+)<', body) == ["1", "1", "1", "1", "1", "0", "0"]
    assert "5 policies \u00b7 5 kinds \u00b7 4 in use" in body
    assert "1 secret named, never shown" in body
    assert "1 provider, keys never shown" in body
    assert 'class="dot tone-violet"' in body


def test_a_row_shows_document_usage_and_created(client: TestClient) -> None:
    body = client.get("/policies").text

    assert body.count(ROW) == 5
    assert "sha256 00000000\u2026000000" in body
    assert "https alpha.example.com \u00b7 https beta.example.com" in body
    assert "3 allow \u00b7 1 deny" in body
    assert "+ 1 home mount \u00b7 ro" in body
    assert "4 of 5 capabilities" in body
    assert "3 profiles" in body and "28 runs \u00b7 1 open" in body
    assert "no profile" in body and "never used" in body
    assert body.count(">Open</a>") == 5
    assert "1 provider \u00b7 1 model \u00b7 secrets alpha-key \u2014 values never shown" in body
    assert "100 000 input \u00b7 10 000 output tokens per run" in body


def test_a_kind_the_web_cannot_draw_yet_is_left_out() -> None:
    later = policy_row(NETPOL) | {"id": "vaultpol_" + "a" * 32, "kind": "vault"}

    rows = policy_rows([policy_row(NETPOL), later], policy_row(NETPOL)["created_at"])

    assert [row.id for row in rows] == [NETPOL]


def test_filters_and_search_narrow_the_table_through_the_api(client: TestClient) -> None:
    assert client.get("/policies", params={"kind": "mount"}).text.count(ROW) == 1
    assert client.get("/policies", params={"kind": "model"}).text.count(ROW) == 1
    assert client.get("/policies", params={"q": "NETPOL_9A07"}).text.count(ROW) == 1
    assert client.get("/policies", params={"q": "3333"}).text.count(ROW) == 1
    assert "no policy matches" in client.get("/policies", params={"q": "missing"}).text


def test_the_network_document_shows_rules_identity_and_json(client: TestClient) -> None:
    body = client.get(f"/policies/{NETPOL}", headers=HX).text

    assert ">IN USE</span>" in body
    assert "ALLOW \u00b7 3 RULES" in body and "DENY \u00b7 1 RULE" in body
    assert "192.0.2.10" in body
    assert "https only \u00b7 3 hosts" in body
    assert "immutable" in body and "CANONICAL DOCUMENT" in body
    assert f'data-copy="{NETPOL}"' in body
    assert ">New from this</a>" in body
    assert ">Edit<" not in body and ">Delete</a>" in body


def test_the_mount_and_shell_documents(client: TestClient) -> None:
    mount = client.get(f"/policies/{MNTPOL}", headers=HX).text
    shell = client.get(f"/policies/{SHELLPOL}", headers=HX).text

    assert "MOUNTS \u00b7 2" in mount and "WORKDIR" in mount and "/naos/api" in mount
    assert "upper disk \u00b7 merge" in mount
    assert "CAPABILITIES \u00b7 4 OF 5" in shell
    assert "not granted" in shell and "git_diff" in shell


def test_the_mcp_document_shows_rules_servers_and_grants(client: TestClient) -> None:
    body = flat(client.get(f"/policies/{MCPPOL}", headers=HX).text)

    assert "RULES \u00b7 5" in body and "SERVERS \u00b7 4" in body
    assert "scope equals admin" in body
    assert "10 calls/min \u00b7 100 calls per Run" in body
    assert "resource docs://beta/" in body
    assert "path starts with /workspace/" in body
    assert "30s \u00b7 60/min" in body and "read_file" in body
    assert "SECRETS GRANTED TO AGENTS \u00b7 1" in body
    assert "rule 3 \u00b7 5 reads per Run" in body
    assert 'hx-get="/secrets/agent-key"' in body and 'hx-get="/mcp/beta"' in body
    assert "secrets__list" not in body
    assert "sec_alpha" not in body


def test_nested_mcp_arguments_are_a_form_error(client: TestClient, writes: list[Any]) -> None:
    fields = {
        "kind": "mcp",
        "name": "alpha-search",
        "rules.0.effect": "allow",
        "rules.0.server": "alpha",
        "rules.0.target": "fetch",
        "rules.0.arguments": "[" * 100_000,
        "rules.0.per_minute": "",
        "rules.0.per_run": "",
    }

    answer = client.post("/policies/new", data=fields, headers=HX)

    assert answer.status_code < 500
    assert "argument constraints must be a JSON object" in answer.text
    assert writes == []


def test_the_mcp_form_turns_grants_into_rules(client: TestClient, writes: list[Any]) -> None:
    form = client.get("/policies/new", params={"kind": "mcp"}, headers=HX).text
    fields = {
        "kind": "mcp",
        "name": "alpha-search",
        "rules.0.effect": "allow",
        "rules.0.server": "alpha",
        "rules.0.target": "*",
        "rules.0.arguments": "",
        "rules.0.per_minute": "",
        "rules.0.per_run": "500",
        "rules.1.effect": "allow",
        "rules.1.server": "alpha",
        "rules.1.target": "docs://alpha/",
        "grants.0.name": "alpha-token",
        "grants.0.reads": "5",
        "list_names": "on",
    }
    client.post("/policies/new", data=fields, headers=HX)

    assert 'value="alpha"' in form and 'value="gamma"' not in form
    assert "SECRETS GRANTED TO AGENTS \u00b7 0" in form
    assert writes[0][2]["name"] == "alpha-search"
    assert writes[0][2]["document"]["rules"] == [
        {"server": "alpha", "effect": "allow", "tool": "*", "max_calls": 500},
        {"server": "alpha", "effect": "allow", "resource": "docs://alpha/"},
        {
            "server": "secrets",
            "tool": "get",
            "effect": "allow",
            "arguments": {"name": {"equals": "alpha-token"}},
            "max_calls": 5,
        },
        {"server": "secrets", "tool": "list", "effect": "allow"},
    ]


def test_new_from_this_maps_an_mcp_document_back(client: TestClient) -> None:
    body = client.get(f"/policies/{MCPPOL}/new", headers=HX).text

    assert "RULES \u00b7 4" in body
    assert 'name="rules.2.target" value="docs://beta/"' in flat(body)
    assert 'name="grants.0.reads" value="5"' in flat(body)
    assert '<option value="agent-key" selected>agent-key</option>' in flat(body)


def test_used_by_lists_profiles_and_runs(client: TestClient) -> None:
    body = client.get(f"/policies/{NETPOL}/used", headers=HX).text

    assert "PROFILES \u00b7 3" in body and ">Open profile</a>" in body
    assert "run_9f21c4" in body and "build-small" in body
    assert "1 open \u00b7 27 finished" in body


def test_the_form_switches_kind_and_adds_rows(client: TestClient) -> None:
    network = client.get("/policies/new", params={"kind": "network"}, headers=HX).text
    added = client.post(
        "/policies/new", data={"kind": "network", "step": "add:deny"}, headers=HX
    ).text

    assert "ALLOW \u00b7 1 OF 64" in network and "DENY \u00b7 0 OF 64" in network
    assert "DENY \u00b7 1 OF 64" in added
    assert WRITES == []


def test_a_new_policy_opens_it(client: TestClient, writes: list[Any]) -> None:
    form = {
        "kind": "network",
        "name": "network_alpha",
        "allow.0.protocol": "https",
        "allow.0.host": "example.com",
        "allow.0.ip": "",
        "deny.0.protocol": "any",
        "deny.0.host": "",
        "deny.0.ip": "192.0.2.10",
    }
    response = client.post("/policies/new", data=form, headers=HX)

    assert response.headers["HX-Redirect"] == "/policies/netpol_new001"
    assert writes[0][2] == {
        "kind": "network",
        "name": "network_alpha",
        "document": {
            "allow": [{"protocol": "https", "host": "example.com"}],
            "deny": [{"ip": "192.0.2.10"}],
        },
    }


def test_an_equivalent_document_shows_the_existing_policy(client: TestClient) -> None:
    names = ("read_file", "grep", "list_dir", "git_status")
    form = {"kind": "shell", "name": "shell_alpha"} | {f"cap.{name}": "on" for name in names}
    body = client.post("/policies/new", data=form, headers=HX).text

    assert "Policy already exists" in body
    assert f"The API answered 200 with {SHELLPOL}" in body
    assert f'hx-get="/policies/{SHELLPOL}"' in body
    assert 'name="cap.grep" value="on"' in body


def test_a_refused_document_shows_the_api_message(client: TestClient) -> None:
    form = {"kind": "mount", "name": "mount_alpha", "workspace": "/etc/alpha"}
    body = client.post("/policies/new", data=form, headers=HX).text

    assert "dialog__error" in body and "outside the allowed mount roots" in body


def test_a_new_form_names_the_policy_after_the_free_letter(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    network_policy = next(row for row in POLICIES if row["id"] == NETPOL)
    monkeypatch.setitem(network_policy, "name", "network_alpha")
    network = client.get("/policies/new", params={"kind": "network"}, headers=HX).text
    model = client.get("/policies/new", params={"kind": "model"}, headers=HX).text
    copied = client.get(f"/policies/{MNTPOL}/new", headers=HX).text

    assert re.search(r'name="name"\s+value="network_beta"', network)
    assert re.search(r'name="name"\s+value="model_alpha"', model)
    assert re.search(r'name="name"\s+value="mount_alpha"', copied)
    assert "unique among model policies" in model


@pytest.mark.parametrize("name", ["", "Alpha Beta"])
def test_a_policy_needs_a_name(client: TestClient, writes: list[Any], name: str) -> None:
    form = {"kind": "shell", "name": name, "cap.grep": "on"}
    body = client.post("/policies/new", data=form, headers=HX).text

    assert "a policy name is 1-64 lowercase letters" in body
    assert writes == []


def test_new_from_this_maps_a_mount_document_back(client: TestClient) -> None:
    body = client.get(f"/policies/{MNTPOL}/new", headers=HX).text

    assert re.search(r'name="workspace"\s+value="/srv/projects/alpha/api"', body)
    assert re.search(r'name="home.0.guest_path"\s+value=".cache/alpha"', body)
    assert "HOME \u00b7 1 OF 32" in body


def test_no_view_renders_a_secret_value(client: TestClient) -> None:
    paths = [f"/policies/{policy}{tail}" for policy in (MCPPOL, MODELPOL) for tail in ("", "/new")]
    for path in ("/policies", *paths):
        body = client.get(path).text
        assert "sec_alpha" not in body and "sec_8c21d0" not in body and "Bearer" not in body


def test_the_model_document_shows_providers_budget_and_secrets(client: TestClient) -> None:
    body = client.get(f"/policies/{MODELPOL}", headers=HX).text

    assert "PROVIDERS \u00b7 1" in body and "https://models.example.com" in body
    assert "api openai" in body and "models alpha-mini" in body
    assert "600s timeout \u00b7 60 requests/min" in body
    assert "BUDGET \u00b7 PER RUN" in body and "100 000" in body and "10 000" in body
    assert "SECRETS \u00b7 1" in body and "expires in 5d" in body
    assert "ENFORCEMENT" not in body


def test_the_model_form_adds_a_provider(client: TestClient) -> None:
    opened = client.get("/policies/new", params={"kind": "model"}, headers=HX).text
    added = client.post(
        "/policies/new",
        data={"kind": "model", "max_input": "2000000", "step": "add:providers"},
        headers=HX,
    ).text

    assert "BUDGET \u00b7 PER RUN" in opened and "PROVIDERS \u00b7 1" in opened
    assert "PROVIDERS \u00b7 1" in added
    assert re.search(r'name="max_input"\s+value="2000000"', added)
    assert WRITES == []


def test_a_new_model_form_starts_with_a_budget_and_a_url(client: TestClient) -> None:
    body = client.get("/policies/new", params={"kind": "model"}, headers=HX).text

    assert re.search(r'name="max_input"\s+value="2000000"', body)
    assert re.search(r'name="max_output"\s+value="200000"', body)
    assert re.search(r'name="providers.0.url"\s+value="https://api.openai.com"', body)
    assert re.search(r'name="providers.0.name"\s+value="openai"', body)
    assert re.search(r'<select[^>]*name="providers.0.credential"[^>]*required', body)
    assert re.search(r'<option value=""\s+selected>pick a secret</option>', body)
    assert re.search(r'<option value="alpha-key"\s*>alpha-key', body)
    assert "openai-key" not in body


def test_picking_a_dialect_sets_its_url_unless_one_was_typed(client: TestClient) -> None:
    form = {
        "kind": "model",
        "providers.0.api": "anthropic",
        "providers.0.url": "https://api.openai.com",
        "providers.1.api": "anthropic",
        "providers.1.url": "https://api.example.com",
    }
    picked = client.post("/policies/new", data=form | {"step": "dialect:providers:0"}, headers=HX)
    typed = client.post("/policies/new", data=form | {"step": "dialect:providers:1"}, headers=HX)

    assert re.search(r'name="providers.0.url"\s+value="https://api.anthropic.com"', picked.text)
    assert re.search(r'name="providers.0.name"\s+value="anthropic"', picked.text)
    assert re.search(r'name="providers.1.url"\s+value="https://api.example.com"', typed.text)
    assert 'hx-vals=\'{"step": "dialect:providers:0"}\'' in picked.text
    assert WRITES == []


def test_gemini_comes_with_its_url_and_models(client: TestClient) -> None:
    form = {"kind": "model", "providers.0.api": "gemini", "step": "dialect:providers:0"}
    body = client.post("/policies/new", data=form, headers=HX).text

    url = "https://generativelanguage.googleapis.com/v1beta/openai"
    assert re.search(rf'name="providers.0.url"\s+value="{url}"', body)
    assert re.search(r'name="providers.0.name"\s+value="gemini"', body)
    assert "gemini-3.1-flash-lite" in body


def test_an_added_provider_starts_at_the_next_api(client: TestClient) -> None:
    form = {"kind": "model", "providers.0.api": "openai", "step": "add:providers"}
    body = client.post("/policies/new", data=form, headers=HX).text

    assert re.search(r'name="providers.1.url"\s+value="https://api.anthropic.com"', body)
    assert re.search(r'name="providers.1.name"\s+value="anthropic"', body)
    assert WRITES == []


def test_a_suggested_model_is_added_once_beside_typed_ones(client: TestClient) -> None:
    form = {
        "kind": "model",
        "providers.0.api": "anthropic",
        "providers.0.models": "alpha-mini",
        "step": "model:providers:0:claude-haiku-5-5",
    }
    added = client.post("/policies/new", data=form, headers=HX).text
    again = client.post(
        "/policies/new", data=form | {"providers.0.models": "claude-haiku-5-5"}, headers=HX
    ).text

    assert re.search(r'name="providers.0.models"\s+value="alpha-mini, claude-haiku-5-5"', added)
    assert 'value="model:providers:0:claude-opus-5-5"' in added
    assert 'value="model:providers:0:claude-haiku-5-5"' not in added
    assert re.search(r'name="providers.0.models"\s+value="claude-haiku-5-5"', again)
    assert WRITES == []


def test_a_bad_provider_name_or_credential_is_explained(
    client: TestClient, writes: list[Any]
) -> None:
    form = {
        "kind": "model",
        "max_input": "2000000",
        "max_output": "200000",
        "providers.0.name": "Alpha",
        "providers.0.api": "openai",
        "providers.0.url": "https://api.example.com",
        "providers.0.models": "alpha-mini",
        "providers.0.credential": "alpha-key",
        "providers.0.timeout": "600",
        "providers.0.requests": "60",
    }
    named = client.post("/policies/new", data=form, headers=HX).text
    keyed = client.post(
        "/policies/new",
        data=form | {"providers.0.name": "alpha", "providers.0.credential": ""},
        headers=HX,
    ).text

    assert "a provider name is 1-32 lowercase letters" in named
    assert "a credential is the name of a secret" in keyed
    assert writes == []


def test_a_credential_outside_the_secrets_is_refused(client: TestClient, writes: list[Any]) -> None:
    form = {
        "kind": "model",
        "max_input": "2000000",
        "max_output": "200000",
        "providers.0.name": "alpha",
        "providers.0.api": "openai",
        "providers.0.url": "https://api.example.com",
        "providers.0.models": "alpha-mini",
        "providers.0.credential": "delta-key",
        "providers.0.timeout": "600",
        "providers.0.requests": "60",
    }
    body = client.post("/policies/new", data=form, headers=HX).text

    assert "provider alpha names delta-key, which is not a secret" in body
    assert writes == []


def test_a_refused_document_names_the_field_but_not_its_value() -> None:
    refused = {
        "loc": ["body", "document", "providers", 0, "url"],
        "msg": "String should have at least 1 character",
        "input": "alpha-value",
    }
    response = httpx.Response(422, json={"detail": [refused]})

    assert detail_of(response) == (
        ": document.providers.0.url: String should have at least 1 character"
    )


def test_a_new_model_policy_sends_the_document(client: TestClient, writes: list[Any]) -> None:
    form = {
        "kind": "model",
        "name": "model_alpha",
        "max_input": "2000000",
        "max_output": "200000",
        "providers.0.name": "alpha",
        "providers.0.api": "anthropic",
        "providers.0.url": "https://api.example.com",
        "providers.0.models": "alpha-large, alpha-mini",
        "providers.0.credential": "alpha-key",
        "providers.0.timeout": "300",
        "providers.0.requests": "30",
    }
    response = client.post("/policies/new", data=form, headers=HX)

    assert response.headers["HX-Redirect"] == "/policies/modelpol_new001"
    assert writes[0][2] == {
        "kind": "model",
        "name": "model_alpha",
        "document": {
            "providers": [
                {
                    "name": "alpha",
                    "api": "anthropic",
                    "url": "https://api.example.com",
                    "credential": "alpha-key",
                    "models": ["alpha-large", "alpha-mini"],
                    "timeout_seconds": 300,
                    "max_requests_per_minute": 30,
                }
            ],
            "max_input_tokens": 2000000,
            "max_output_tokens": 200000,
        },
    }


def test_granted_provider_tools_are_sent(client: TestClient, writes: list[Any]) -> None:
    form = {
        "kind": "model",
        "name": "model_alpha",
        "max_input": "2000000",
        "max_output": "200000",
        "providers.0.name": "alpha",
        "providers.0.api": "anthropic",
        "providers.0.url": "https://api.example.com",
        "providers.0.models": "alpha-large",
        "providers.0.credential": "alpha-key",
        "providers.0.tools": "web_search, web_fetch",
    }
    response = client.post("/policies/new", data=form, headers=HX)

    assert response.headers["HX-Redirect"] == "/policies/modelpol_new001"
    provider = writes[0][2]["document"]["providers"][0]
    assert provider["provider_tools"] == ["web_search", "web_fetch"]


def test_editing_a_model_document_keeps_its_provider_tools_and_subscription() -> None:
    provider = {
        "name": "alpha",
        "api": "anthropic",
        "url": "https://api.example.com",
        "credential": "alpha-key",
        "models": ["alpha-large"],
        "timeout_seconds": 300,
        "max_requests_per_minute": 30,
    }
    limits = {"max_input_tokens": 1000, "max_output_tokens": 100}
    granted = {"providers": [provider | {"provider_tools": ["web_search"]}]} | limits
    plain = {"providers": [provider]} | limits
    subscription = {"providers": [provider | {"subscription": True}]} | limits

    for document in (granted, plain, subscription):
        form = from_document({"kind": "model", "document": document, "name": "model_alpha"})
        assert form.document()["providers"] == document["providers"]


def test_a_subscription_survives_the_edit_form(client: TestClient, writes: list[Any]) -> None:
    form = {
        "kind": "model",
        "name": "model_alpha",
        "max_input": "2000000",
        "max_output": "200000",
        "providers.0.name": "claude",
        "providers.0.api": "anthropic",
        "providers.0.url": "https://api.anthropic.com",
        "providers.0.models": "delta-max",
        "providers.0.credential": "alpha-key",
        "providers.0.subscription": "yes",
    }
    response = client.post("/policies/new", data=form, headers=HX)

    assert response.headers["HX-Redirect"] == "/policies/modelpol_new001"
    assert writes[0][2]["document"]["providers"][0]["subscription"] is True
    shown = client.post("/policies/new", data=form | {"max_input": "plenty"}, headers=HX).text
    assert re.search(r'<option value="yes"\s+selected>subscription</option>', shown)


def _anthropic(**fields: str) -> dict[str, str]:
    return {
        "kind": "model",
        "max_input": "2000000",
        "providers.0.name": "claude",
        "providers.0.api": "anthropic",
        "providers.0.url": "https://api.anthropic.com",
        "providers.0.models": "delta-max",
        "providers.0.credential": "gamma-key",
    } | fields


def test_only_an_anthropic_provider_offers_a_subscription(client: TestClient) -> None:
    offered = client.post("/policies/new", data=_anthropic(step="access:providers:0"), headers=HX)
    openai = _anthropic(**{"providers.0.api": "openai", "step": "access:providers:0"})
    plain = client.post("/policies/new", data=openai, headers=HX).text

    assert re.search(r'<select[^>]*name="providers\.0\.subscription"', offered.text)
    assert re.search(r'<option value=""\s+selected>api key</option>', offered.text)
    assert "claude setup-token" not in offered.text
    assert "providers.0.subscription" not in plain


def test_a_chosen_subscription_explains_its_token(client: TestClient) -> None:
    chosen = _anthropic(step="access:providers:0", **{"providers.0.subscription": "yes"})
    body = client.post("/policies/new", data=chosen, headers=HX).text

    assert re.search(r'<option value="yes"\s+selected>subscription</option>', body)
    assert "claude setup-token" in body and "claude harness" in body
    assert WRITES == []


def test_a_subscription_offers_only_mounted_secrets_and_a_new_one(client: TestClient) -> None:
    chosen = _anthropic(step="access:providers:0", **{"providers.0.subscription": "yes"})
    key = _anthropic(step="access:providers:0")

    body = client.post("/policies/new", data=chosen, headers=HX).text
    plain = client.post("/policies/new", data=key, headers=HX).text

    offered = re.findall(r'<option value="([a-z-]+)"', _credential(body))
    assert offered == ["gamma-key"]
    assert "/run/secrets/gamma" in _credential(body)
    assert 'href="/secrets/_new?mount=yes">+ New secret</a>' in body
    assert {"alpha-key", "gamma-key"} <= set(
        re.findall(r'<option value="([a-z-]+)"', _credential(plain))
    )
    assert "+ New secret" not in plain


def _credential(body: str) -> str:
    return body[body.index('name="providers.0.credential"') :].split("</select>")[0]


def test_a_new_secret_from_the_model_form_starts_mounted(client: TestClient) -> None:
    body = client.get("/secrets/_new?mount=yes", headers=HX).text

    assert re.search(r'<option value="yes"\s+selected>yes</option>', body)


def test_a_coded_refusal_shows_the_web_s_sentence_and_its_id_only() -> None:
    def answer(code: str) -> httpx.Response:
        return httpx.Response(422, json={"error": code, "error_id": "ab12cd", "detail": "canary"})

    assert refusal_of(answer("subscription_token_not_mounted")) == (
        "Not started: the subscription token of the model policy has no Mount. Turn its Mount on "
        "under Secrets, then Save & run again. \u00b7 error ab12cd"
    )
    assert refusal_of(answer("alpha_unknown")) == "The api refused this. \u00b7 error ab12cd"
    assert refusal_of(answer("internal")) == ""
    assert refusal_of(httpx.Response(422, json={"detail": "canary"})) == ""
    for code in REFUSALS:
        assert "canary" not in refusal_of(answer(code))


def test_the_model_document_shows_a_subscription(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = policy_row(MODELPOL)["document"]["providers"][0] | {
        "name": "claude",
        "api": "anthropic",
        "url": "https://api.anthropic.com",
        "credential": "gamma-key",
        "subscription": True,
    }
    document = policy_row(MODELPOL)["document"] | {"providers": [provider]}
    monkeypatch.setitem(policy_row(MODELPOL), "document", document)

    body = client.get(f"/policies/{MODELPOL}", headers=HX).text

    assert '<code class="profile__tag">subscription</code>' in body
    assert "access subscription" in body and "claude harness" in body
    assert "mounted \u00b7 no expiry" in body


def test_a_plain_model_document_names_no_subscription(client: TestClient) -> None:
    body = client.get(f"/policies/{MODELPOL}", headers=HX).text

    assert "subscription" not in body and "mounted" not in body


def test_a_model_budget_must_be_a_number(client: TestClient, writes: list[Any]) -> None:
    form = {"kind": "model", "max_input": "plenty", "max_output": "200000"}
    body = client.post("/policies/new", data=form, headers=HX).text

    assert "max input tokens must be a whole number" in body
    assert writes == []


def test_new_from_this_maps_a_model_document_back(client: TestClient) -> None:
    body = client.get(f"/policies/{MODELPOL}/new", headers=HX).text

    assert re.search(r'name="max_input"\s+value="100000"', body)
    assert re.search(r'name="providers.0.models"\s+value="alpha-mini"', body)
    assert re.search(r'<option value="openai"\s+selected>', body)


def test_delete_asks_yes_or_no_for_a_policy_nothing_names(client: TestClient) -> None:
    panel = client.get(f"/policies/{MNTPOL}", headers=HX).text
    body = client.get(f"/policies/{MNTPOL}/delete", headers=HX).text

    assert f'href="/policies/{MNTPOL}/delete"' in panel
    assert f"Delete {MNTPOL}?" in body
    assert 'class="button button--danger" type="submit">Yes<' in body
    assert ">No</a>" in body


def test_delete_is_refused_up_front_only_while_a_policy_is_in_use(
    client: TestClient, writes: list[Any]
) -> None:
    named = client.get(f"/policies/{NETPOL}/delete", headers=HX).text
    taken = client.get(f"/policies/{SHELLPOL}/delete", headers=HX).text

    assert "cannot be deleted" in named
    assert "is named by 3 profiles and used by 1 unfinished run" in named
    assert ">Yes<" not in named and ">OK</a>" in named
    assert "cannot be deleted" not in taken and ">Yes<" in taken
    assert writes == []


def test_a_refusal_from_the_api_reopens_the_policy_dialog(client: TestClient) -> None:
    body = client.post(f"/policies/{NETPOL}/delete", headers=HX).text

    assert "cannot be deleted" in body
    assert html.escape(REFUSALS["policy_busy"], quote=False) in body


def test_a_confirmed_policy_delete_goes_back_to_the_list(
    client: TestClient, writes: list[Any]
) -> None:
    response = client.post(f"/policies/{MNTPOL}/delete", headers=HX)

    assert response.headers["HX-Redirect"] == "/policies"
    assert writes[0][:2] == ("DELETE", f"/policies/{MNTPOL}")


def test_a_named_policy_shows_its_name_not_its_id(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(policy_row(NETPOL), "name", "network_alpha")
    monkeypatch.setitem(policy_row(SHELLPOL), "name", "shell_alpha")
    listed = client.get("/policies").text
    panel = client.get(f"/policies/{NETPOL}", headers=HX).text
    deleting = flat(client.get(f"/policies/{NETPOL}/delete", headers=HX).text)
    names = ("read_file", "grep", "list_dir", "git_status")
    form = {"kind": "shell", "name": "shell_alpha"} | {f"cap.{name}": "on" for name in names}
    exists = client.post("/policies/new", data=form, headers=HX).text

    assert '<span class="run__strong">network_alpha</span>' in listed
    assert "Search policy name, id or digest" in listed
    assert '<h2 class="panel__name">network_alpha</h2>' in panel
    assert "network policy network_alpha \u00b7" in deleting
    assert "The API answered 200 with shell_alpha" in exists


ARABIC_TWO = chr(0x662)


def test_malformed_form_input_is_refused_without_a_server_error(client: TestClient) -> None:
    raw = {"Content-Type": "application/x-www-form-urlencoded"} | HX
    not_utf8 = client.post("/policies/new", content=b"kind=network&name=\xff", headers=raw)
    too_large = client.post(
        "/policies/new", content=b"name=" + b"a" * (1024 * 1024 + 1), headers=raw
    )
    many = {f"allow.{n}.host": "example.com" for n in range(500)} | {"kind": "network"}
    listed = client.post("/policies/new", data=many | {"step": "add:allow"}, headers=HX)
    digits = {
        "kind": "mcp",
        "rules." + ARABIC_TWO + ".server": "alpha",
        "step": "drop:rules:" + ARABIC_TWO,
    }
    unicode_index = client.post("/policies/new", data=digits, headers=HX)

    assert (not_utf8.status_code, too_large.status_code) == (400, 413)
    assert listed.status_code == 200
    assert listed.text.count('name="allow.') <= 64 * 3
    assert unicode_index.status_code == 200


MCP_ROWS = {
    "kind": "mcp",
    "name": "alpha-search",
    "rules.0.effect": "allow",
    "rules.0.server": "alpha",
    "rules.0.target": "*",
    "rules.0.arguments": "",
    "rules.0.per_minute": "",
    "rules.0.per_run": "500",
    "rules.1.effect": "deny",
    "rules.1.server": "alpha",
    "rules.1.target": "drop_*",
    "rules.1.arguments": "",
    "rules.1.per_minute": "",
    "rules.1.per_run": "",
    "grants.0.name": "alpha-token",
    "grants.0.reads": "",
}


def test_the_mcp_rules_switch_to_json_and_back(client: TestClient, writes: list[Any]) -> None:
    as_json = client.post("/policies/new", data=MCP_ROWS | {"step": "mode:json"}, headers=HX).text
    rules = [
        {"server": "alpha", "effect": "allow", "tool": "*", "max_calls": 500},
        {"server": "alpha", "effect": "deny", "tool": "drop_*"},
    ]
    text = json.dumps(rules, indent=2)
    rows = {key: value for key, value in MCP_ROWS.items() if not key.startswith("rules.")}
    as_form = client.post(
        "/policies/new", data=rows | {"rules_json": text, "step": "mode:form"}, headers=HX
    ).text

    assert "data-rules-json" in as_json and text in html.unescape(as_json)
    assert "RULES · 2" in as_json and 'name="grants.0.name"' in as_json
    assert 'name="rules.1.target" value="drop_*"' in flat(as_form)
    assert "data-rules-json" not in as_form
    assert writes == []


def test_the_mcp_rules_are_created_from_json(client: TestClient, writes: list[Any]) -> None:
    rows = {key: value for key, value in MCP_ROWS.items() if not key.startswith("rules.")}
    rules = [{"server": "alpha", "effect": "deny", "tool": "drop_*"}]

    client.post("/policies/new", data=rows | {"rules_json": json.dumps(rules)}, headers=HX)
    broken = client.post("/policies/new", data=rows | {"rules_json": "[{"}, headers=HX)
    unshown = client.post(
        "/policies/new",
        data=rows
        | {"rules_json": json.dumps([{"server": "alpha", "note": 1}]), "step": "mode:form"},
        headers=HX,
    )

    assert writes[0][2]["document"]["rules"][0] == rules[0]
    assert writes[0][2]["document"]["rules"][1]["server"] == "secrets"
    assert "the rules must be valid JSON" in broken.text
    assert "a rule holds note, which the rows cannot show" in unshown.text
    assert len(writes) == 1


def test_the_tools_of_a_server_are_suggested(client: TestClient) -> None:
    listed = client.get("/mcp/alpha/tools").json()
    missing = client.get("/mcp/omega/tools")

    assert [tool["name"] for tool in listed["tools"]] == ["drop_plan", "search"]
    assert listed["note"] == "alpha has 2 tools · via runner rnr_alpha · now"
    assert missing.status_code == 404 and missing.json()["tools"] == []
