import argparse
import ipaddress
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import IO

from alembic.util import CommandError

from naos_api import credentials, schema
from naos_api.db import Database
from naos_api.settings import get_settings

STDIN = "-"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # urllib carries the Authorization header to wherever a redirect points.
    def redirect_request(self, *_: object) -> None:
        return None


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="naos-api")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate", help="bring the database to the head revision")
    commands.add_parser("downgrade", help="take the database one revision back")
    sign = commands.add_parser("sign", help="print the headers that sign one operator request")
    sign.add_argument("method")
    sign.add_argument("target", help="the path with its query, as the request sends it")
    sign.add_argument("--body", help="a file holding the request body, - for stdin")
    sign.add_argument("--data", help="the request body itself")
    sign.add_argument("--api", default=os.environ.get("NAOS_API_URL", "http://127.0.0.1:8080"))
    sign.add_argument("--token-file", default=os.environ.get("NAOS_OPERATOR_TOKEN_FILE"))
    args = parser.parse_args(argv)
    if args.command == "sign":
        return _sign(args)

    db = Database(get_settings().database_url)
    try:
        if args.command == "migrate":
            revision: str | None = schema.migrate(db.engine)
        else:
            revision = schema.downgrade(db.engine)
    except (schema.SchemaError, CommandError) as err:
        print(f"naos-api: {err}", file=sys.stderr)
        return 1
    finally:
        db.engine.dispose()
    print(f"database at {revision or 'base'}")
    return 0


def _api_url(raw: str) -> str | None:
    """The api the token may go to: https, or plain http to this host only."""
    try:
        url = urllib.parse.urlsplit(raw)
        host = url.hostname or ""
        url.port  # noqa: B018  raises on a port that is not a number
    except ValueError:
        return None
    if not host or url.username is not None or url.query or url.fragment:
        return None
    if url.scheme == "https":
        return raw.rstrip("/")
    try:
        loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    return raw.rstrip("/") if url.scheme == "http" and loopback else None


def _open(request: urllib.request.Request, timeout: float) -> IO[bytes]:
    answer: IO[bytes] = _OPENER.open(request, timeout=timeout)
    return answer


# Logs in with the operator token and prints the headers, one per line, ready for curl -H.
def _sign(args: argparse.Namespace) -> int:
    api = _api_url(args.api)
    if api is None:
        print("naos-api: --api is an https url, or http to localhost", file=sys.stderr)
        return 1
    if not args.token_file:
        print(
            "naos-api: --token-file or NAOS_OPERATOR_TOKEN_FILE names the operator token",
            file=sys.stderr,
        )
        return 1
    from_stdin = args.token_file == STDIN
    if from_stdin and args.body == STDIN:
        print("naos-api: only one of the token and the body can come on stdin", file=sys.stderr)
        return 1
    if from_stdin:
        token = sys.stdin.read().strip()
    else:
        with open(args.token_file) as file:
            token = file.read().strip()
    body = (args.data or "").encode()
    if args.body == STDIN:
        body = sys.stdin.buffer.read()
    elif args.body:
        with open(args.body, "rb") as file:
            body = file.read()
    login = urllib.request.Request(  # noqa: S310  _api_url allowed only https or loopback http
        f"{api}/api/v1/auth/credential",
        method="POST",
        headers={"Authorization": f"Bearer {token}"},
    )
    try:
        with _open(login, timeout=10) as answer:
            issued = credentials.Issued(**json.load(answer))
    except (urllib.error.URLError, ValueError, TypeError) as err:
        print(f"naos-api: the api refused the login: {err}", file=sys.stderr)
        return 1
    for name, value in credentials.headers(
        issued, args.method, args.target, body, int(time.time())
    ).items():
        print(f"{name}: {value}")
    return 0
