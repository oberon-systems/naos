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
from pydantic import ValidationError
from sqlmodel import Session, col, select

from naos_api import credentials, schema
from naos_api.db import Database
from naos_api.errors import DomainError
from naos_api.models import Image
from naos_api.routes.images import ImageCreate, register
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
    sign.add_argument("--user", default=os.environ.get("NAOS_USER", "admin"))
    sign.add_argument("--password-file", default=os.environ.get("NAOS_PASSWORD_FILE"))
    image = commands.add_parser(
        "register-image", help="add an image to the catalog unless its digest is there already"
    )
    image.add_argument("--body", default=STDIN, help="a file holding the image json, - for stdin")
    args = parser.parse_args(argv)
    if args.command == "sign":
        return _sign(args)
    if args.command == "register-image":
        return _register_image(args.body)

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


# Logs in as the user and prints the headers, one per line, ready for curl -H.
def _sign(args: argparse.Namespace) -> int:
    api = _api_url(args.api)
    if api is None:
        print("naos-api: --api is an https url, or http to localhost", file=sys.stderr)
        return 1
    if not args.password_file:
        print(
            "naos-api: --password-file or NAOS_PASSWORD_FILE names the user's password",
            file=sys.stderr,
        )
        return 1
    from_stdin = args.password_file == STDIN
    if from_stdin and args.body == STDIN:
        print("naos-api: only one of the password and the body can come on stdin", file=sys.stderr)
        return 1
    if from_stdin:
        password = sys.stdin.readline().rstrip("\n")
    else:
        with open(args.password_file) as file:
            password = file.readline().rstrip("\n")
    body = (args.data or "").encode()
    if args.body == STDIN:
        body = sys.stdin.buffer.read()
    elif args.body:
        with open(args.body, "rb") as file:
            body = file.read()
    login = urllib.request.Request(  # noqa: S310  _api_url allowed only https or loopback http
        f"{api}/api/v1/auth/login",
        method="POST",
        data=json.dumps({"name": args.user, "password": password}).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with _open(login, timeout=10) as answer:
            issued_json = json.load(answer)
        issued = credentials.Issued(
            issued_json["credential"], issued_json["key"], issued_json["expires_at"]
        )
    except (urllib.error.URLError, ValueError, TypeError, KeyError) as err:
        print(f"naos-api: the api refused the login: {err}", file=sys.stderr)
        return 1
    if issued_json.get("must_change"):
        print(f"naos-api: {args.user} must change the password first", file=sys.stderr)
    for name, value in credentials.headers(
        issued, args.method, args.target, body, int(time.time())
    ).items():
        print(f"{name}: {value}")
    return 0


# For whoever runs the stack: no login, so the installer needs no password; audited as system.
def _register_image(source: str) -> int:
    try:
        if source == STDIN:
            raw = sys.stdin.read()
        else:
            with open(source) as file:
                raw = file.read()
        body = ImageCreate.model_validate_json(raw)
    except (OSError, ValidationError) as err:
        print(f"naos-api: not an image: {err}", file=sys.stderr)
        return 1
    db = Database(get_settings().database_url)
    try:
        with Session(db.engine) as session:
            held = session.exec(select(Image).where(col(Image.digest) == body.digest)).first()
            if held is not None:
                print(f"image {held.id} already holds {body.digest}")
                return 0
            image, created = register(session, body, actor="system")
            image_id = image.id
    except DomainError as err:
        print(f"naos-api: {err}", file=sys.stderr)
        return 1
    finally:
        db.engine.dispose()
    print(f"{'registered' if created else 'already registered'} image {image_id}")
    return 0
