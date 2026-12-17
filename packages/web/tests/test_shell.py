import hashlib
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from naos_web.pages import NAV

STATIC = Path(__file__).parents[1] / "src/naos_web/static"

PATHS = [page.href for page in NAV]
# The pages not built yet are still the bare shell 10a built; those tiles stay empty.
BUILT = {
    "runs",
    "runners",
    "images",
    "profiles",
    "sandboxes",
    "policies",
    "mcp",
    "a2a",
    "secrets",
    "audit",
    "users",
}
UNFILLED = [page.href for page in NAV if page.key not in BUILT]


@pytest.mark.parametrize("path", PATHS)
def test_every_list_page_renders(client: TestClient, path: str) -> None:
    response = client.get(path)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")


@pytest.mark.parametrize("path", PATHS)
def test_every_list_page_shares_the_shell(client: TestClient, path: str) -> None:
    body = client.get(path).text
    assert body.count('<header class="topbar">') == 1
    assert body.count('<a class="brand" href="/runs">naos</a>') == 1
    assert body.count('class="content"') == 1
    for page in NAV:
        assert f'href="{page.href}"' in body
    assert ">New Run</a>" in body


@pytest.mark.parametrize("page", NAV, ids=[page.key for page in NAV])
def test_active_nav_item_is_the_current_page(client: TestClient, page) -> None:  # type: ignore[no-untyped-def]
    body = client.get(page.href).text
    assert body.count("nav__item--active") == 1
    active = body.split("nav__item--active", 1)[1]
    assert active.split(">", 1)[1].startswith(page.title)


@pytest.mark.parametrize("page", NAV, ids=[page.key for page in NAV])
def test_every_list_page_shows_its_tiles(client: TestClient, page) -> None:  # type: ignore[no-untyped-def]
    body = client.get(page.href).text
    count = 7 if page.key == "policies" else 4
    assert len(page.tiles) == count
    assert body.count('class="tile"') == count
    for tile in page.tiles:
        assert f'tone-{tile.tone}"></span>' in body
        assert tile.label in body


@pytest.mark.parametrize("page", NAV, ids=[page.key for page in NAV])
def test_page_header_follows_the_board(client: TestClient, page) -> None:  # type: ignore[no-untyped-def]
    body = client.get(page.href).text
    if not page.header:
        assert "page-header" not in body
        return
    assert f'<h1 class="page-header__title">{page.heading or page.title}</h1>' in body
    assert page.chip is not None
    assert page.chip.label in body
    assert page.action is not None
    assert f">{page.action.label}</a>" in body


@pytest.mark.parametrize("path", UNFILLED)
def test_no_tile_values_are_invented(client: TestClient, path: str) -> None:
    body = client.get(path).text
    assert "tile__number" not in body
    assert "tile__note" not in body
    assert "page-header__subtitle" not in body


def test_index_redirects_to_runs(client: TestClient) -> None:
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 307
    assert response.headers["location"] == "/runs"


def test_htmx_is_served_from_the_application(client: TestClient) -> None:
    body = client.get("/runs").text
    assert 'src="/static/vendor/htmx.min.js?v=' in body
    assert "//unpkg" not in body
    assert "fonts.googleapis.com" not in body
    assert client.get("/static/vendor/htmx.min.js").status_code == 200
    assert client.get("/static/naos.css").status_code == 200


@pytest.mark.parametrize("path", ["/runs", "/runs/run_9f21c4/terminal?window=1"])
def test_scripts_are_loaded_by_a_url_their_content_names(client: TestClient, path: str) -> None:
    body = client.get(path).text
    digest = hashlib.sha256((STATIC / "terminal.js").read_bytes()).hexdigest()[:12]

    assert f'src="/static/terminal.js?v={digest}"' in body
    assert not re.search(r'(src|href)="/static/[^"?]+"', body)
    response = client.get(f"/static/terminal.js?v={digest}")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache"


def test_static_files_are_revalidated_on_every_load(client: TestClient) -> None:
    response = client.get("/static/terminal.js")

    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["etag"]


def test_the_terminal_loads_xterm_and_its_renderers_from_the_application(
    client: TestClient,
) -> None:
    body = client.get("/runs").text
    names = ("xterm.js", "xterm-addon-fit.js", "xterm-addon-webgl.js")
    for name in names:
        assert f'src="/static/vendor/{name}?v=' in body
        assert client.get(f"/static/vendor/{name}").status_code == 200
    # the addons need the core, and terminal.js needs all of them
    order = [body.index(f"vendor/{name}") for name in names] + [body.index("/static/terminal.js")]
    assert order == sorted(order)


def test_the_rules_editor_loads_codemirror_before_its_script(client: TestClient) -> None:
    body = client.get("/policies").text

    assert client.get("/static/vendor/codemirror.js").status_code == 200
    assert client.get("/static/tools.js").status_code == 200
    assert body.index("vendor/codemirror.js") < body.index("/static/tools.js")


def test_every_answer_names_the_build_the_page_was_loaded_with(client: TestClient) -> None:
    page = client.get("/policies")
    script = client.get("/static/dialog.js")
    build = re.search(r'<meta name="naos-build" content="([0-9a-f]{12})">', page.text)

    assert build is not None
    assert page.headers["x-naos-build"] == script.headers["x-naos-build"] == build[1]
    assert page.headers["cache-control"] == script.headers["cache-control"] == "no-cache"
