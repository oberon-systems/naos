import re

from fastapi import HTTPException
from starlette.datastructures import Headers
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

# JSON carries NUL only as \u0000; after an even run of backslashes that is literal text.
JSON_NUL = re.compile(rb"(?<!\\)(?:\\\\)*\\u0000", re.IGNORECASE)
REFUSED = {
    "detail": [
        {"loc": ["request"], "msg": "text cannot hold a NUL character", "type": "value_error"}
    ]
}


class NoNul:
    """PostgreSQL refuses NUL in a text value, so a request carrying one is refused here."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        query: bytes = scope.get("query_string", b"")
        if "\x00" in scope["path"] or b"\x00" in query or b"%00" in query:
            await self.refuse(scope, receive, send)
            return
        is_json = "json" in Headers(scope=scope).get("content-type", "")
        if scope["type"] != "http" or not is_json:
            await self.app(scope, receive, send)
            return
        messages: list[Message] = []
        try:
            while True:
                message = await receive()
                messages.append(message)
                if message["type"] != "http.request" or not message.get("more_body", False):
                    break
        except HTTPException as err:
            await PlainTextResponse(str(err.detail), err.status_code)(scope, receive, send)
            return
        body = b"".join(message.get("body", b"") for message in messages)
        if b"\x00" in body or JSON_NUL.search(body):
            await self.refuse(scope, receive, send)
            return

        async def replay() -> Message:
            return messages.pop(0) if messages else await receive()

        await self.app(scope, replay, send)

    @staticmethod
    async def refuse(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008, "reason": "NUL in the request"})
            return
        await JSONResponse(REFUSED, status_code=422)(scope, receive, send)
