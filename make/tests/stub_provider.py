"""Stubs for the smoke test, over https: a model provider of both dialects and a local image."""

import json
import os
import re
import shutil
import ssl
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

OUTPUT_TOKENS = 5
# A tool of the runner's gates under the name an agent gives it once its naos MCP server
# answered; Claude Code first sends only the name.
GATE_TOOL = re.compile(r"naos_+secrets__list")


def said(who: str, request: dict[str, object]) -> str:
    """The answer smoke looks for in what an agent prints."""
    gates = GATE_TOOL.search(json.dumps(request))
    return f"{who}-said-hi" + ("-with-gates" if gates else "")


class Provider(BaseHTTPRequestHandler):
    def _key(self) -> str | None:
        if self.path.startswith("/v1/messages"):
            return self.headers.get("x-api-key")
        auth = self.headers.get("authorization", "")
        return auth.removeprefix("Bearer ") if auth.startswith("Bearer ") else None

    def _send(self, status: int, body: bytes, kind: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("content-type", kind)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        image = os.environ.get("STUB_IMAGE")
        if not image or self.path != f"/{os.path.basename(image)}":
            self._send(404, b"{}")
            return
        with open(image, "rb") as source:
            self.send_response(200)
            self.send_header("content-type", "application/octet-stream")
            self.send_header("content-length", str(os.fstat(source.fileno()).st_size))
            self.end_headers()
            shutil.copyfileobj(source, self.wfile, 1024 * 1024)

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length", "0"))
        request = json.loads(self.rfile.read(length) or b"{}")
        anthropic = self.path.startswith("/v1/messages")
        expected = os.environ["STUB_ANTHROPIC_KEY" if anthropic else "STUB_OPENAI_KEY"]
        key = self._key()
        if key != expected:
            self._send(401, json.dumps({"error": {"message": "wrong key"}}).encode())
            return
        # The key comes back on purpose: the gateway must replace it before the guest sees it.
        echo = f"echo-{key}"
        if anthropic:
            self._anthropic(request, echo)
        else:
            self._openai(request, echo)

    def _openai(self, request: dict[str, object], echo: str) -> None:
        usage = {"prompt_tokens": 3, "completion_tokens": OUTPUT_TOKENS}
        if not request.get("stream"):
            message = {"role": "assistant", "content": said("openai", request)}
            answer = {
                "id": echo,
                "object": "chat.completion",
                "model": request["model"],
                "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
                "usage": usage,
            }
            self._send(200, json.dumps(answer).encode())
            return
        options = request.get("stream_options")
        with_usage = isinstance(options, dict) and options.get("include_usage")
        base = {"id": echo, "object": "chat.completion.chunk", "model": request["model"]}
        delta = {"role": "assistant", "content": said("openai", request)}
        chunks: list[dict[str, object]] = [
            base | {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
            base | {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]
        if with_usage:
            chunks.append(base | {"choices": [], "usage": usage})
        events = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"
        self._send(200, events.encode(), "text/event-stream")

    def _anthropic(self, request: dict[str, object], echo: str) -> None:
        usage = {"input_tokens": 3, "output_tokens": OUTPUT_TOKENS}
        message = {"id": echo, "type": "message", "role": "assistant", "model": request["model"]}
        end = {"stop_reason": "end_turn", "stop_sequence": None}
        if not request.get("stream"):
            content = [{"type": "text", "text": said("anthropic", request)}]
            answer = message | end | {"content": content, "usage": usage}
            self._send(200, json.dumps(answer).encode())
            return
        start = message | {"content": [], "usage": {"input_tokens": 3, "output_tokens": 1}}
        block = {"type": "text", "text": ""}
        delta = {"type": "text_delta", "text": said("anthropic", request)}
        events = [
            ("message_start", {"type": "message_start", "message": start}),
            (
                "content_block_start",
                {"type": "content_block_start", "index": 0, "content_block": block},
            ),
            ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": delta}),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            (
                "message_delta",
                {"type": "message_delta", "delta": end, "usage": {"output_tokens": OUTPUT_TOKENS}},
            ),
            ("message_stop", {"type": "message_stop"}),
        ]
        body = "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events)
        self._send(200, body.encode(), "text/event-stream")


def main() -> None:
    port, cert, key = int(sys.argv[1]), sys.argv[2], sys.argv[3]
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server = ThreadingHTTPServer(("127.0.0.1", port), Provider)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
