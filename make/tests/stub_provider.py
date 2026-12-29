"""Stubs for the smoke test: a model provider of every dialect, a local image, an MCP server and
an A2A agent."""

import json
import os
import re
import shutil
import ssl
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

OUTPUT_TOKENS = 5
# A tool of the runner's gates under the name an agent gives it once its naos MCP server
# answered; Kimi Code merges its underscores. Claude Code first sends only the name. Codex sends
# the tool in a namespace of the server, or only the namespace when its model searches for tools.
GATE_TOOL = re.compile(
    r"naos_+secrets_+list|Deferred tool namespaces:\\n(?:- [^\\]*\\n)*- mcp__naos[:\\]"
)
LITE = "x-openai-internal-codex-responses-lite"
GOOGLE = "/v1beta/models/"
# A task naming this stays open long enough for smoke to cancel it.
SLOW = "naos-slow-task"


def entries(value: object) -> list[dict[str, object]]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def has_gates(request: dict[str, object]) -> bool:
    for tool in entries(request.get("tools")):
        names = [inner.get("name") for inner in entries(tool.get("tools"))]
        if tool.get("name") == "mcp__naos" and "secrets__list" in names:
            return True
    return GATE_TOOL.search(json.dumps(request)) is not None


def said(who: str, request: dict[str, object]) -> str:
    """The answer smoke looks for in what an agent prints."""
    return f"{who}-said-hi" + ("-with-gates" if has_gates(request) else "")


class Provider(BaseHTTPRequestHandler):
    def _key(self) -> str | None:
        if self.path.startswith("/v1/messages"):
            return self.headers.get("x-api-key")
        if self.path.startswith(GOOGLE):
            return self.headers.get("x-goog-api-key")
        auth = self.headers.get("authorization", "")
        return auth.removeprefix("Bearer ") if auth.startswith("Bearer ") else None

    def _send(self, status: int, body: bytes, kind: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("content-type", kind)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        served = [os.environ.get(name) for name in ("STUB_IMAGE", "STUB_SANDBOX")]
        image = next(
            (path for path in served if path and self.path == f"/{os.path.basename(path)}"), None
        )
        if image is None:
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
        # A subscription logs in with its token as a bearer, under Anthropic's OAuth beta.
        subscription = anthropic and key is None
        if subscription:
            auth = self.headers.get("authorization", "")
            key = auth.removeprefix("Bearer ") if auth.startswith("Bearer ") else None
            expected = os.environ["STUB_SUBSCRIPTION_TOKEN"]
            if "oauth-2025-04-20" not in self.headers.get("anthropic-beta", ""):
                key = None
        if key != expected:
            self._send(401, json.dumps({"error": {"message": "wrong key"}}).encode())
            return
        if SLOW in json.dumps(request):
            time.sleep(90)
        # The key comes back on purpose: the gateway must replace it before the guest sees it.
        echo = f"echo-{key}"
        if anthropic:
            self._anthropic(request, echo, "claude" if subscription else "anthropic")
        elif self.path.startswith(GOOGLE):
            self._google(request, echo)
        elif self.path.startswith("/v1/responses"):
            self._responses(request, echo)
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

    def _responses(self, request: dict[str, object], echo: str) -> None:
        items = [item.get("type") for item in entries(request.get("input"))]
        if "additional_tools" in items and self.headers.get(LITE) != "true":
            self._send(400, json.dumps({"error": {"message": f"{LITE} is missing"}}).encode())
            return
        text = {"type": "output_text", "text": said("openai", request), "annotations": []}
        message = {"id": "msg_1", "type": "message", "role": "assistant", "status": "completed"}
        item = message | {"content": [text]}
        usage = {"input_tokens": 3, "output_tokens": OUTPUT_TOKENS}
        answer = {
            "id": echo,
            "object": "response",
            "model": request["model"],
            "status": "completed",
            "output": [item],
            "usage": usage | {"total_tokens": 3 + OUTPUT_TOKENS},
        }
        if not request.get("stream"):
            self._send(200, json.dumps(answer).encode())
            return
        started = answer | {"status": "in_progress", "output": [], "usage": None}
        events: list[tuple[str, dict[str, object]]] = [
            ("response.created", {"response": started}),
            ("response.output_item.added", {"output_index": 0, "item": item}),
            ("response.output_item.done", {"output_index": 0, "item": item}),
            ("response.completed", {"response": answer}),
        ]
        body = "".join(
            f"event: {name}\ndata: {json.dumps({'type': name} | data)}\n\n" for name, data in events
        )
        self._send(200, body.encode(), "text/event-stream")

    def _google(self, request: dict[str, object], echo: str) -> None:
        call = self.path.split("?")[0].rsplit(":", 1)[-1]
        if call == "countTokens":
            self._send(200, json.dumps({"totalTokens": 3}).encode())
            return
        content = {"role": "model", "parts": [{"text": said("gemini", request)}]}
        answer = {
            "candidates": [{"content": content, "finishReason": "STOP", "index": 0}],
            "usageMetadata": {
                "promptTokenCount": 3,
                "candidatesTokenCount": OUTPUT_TOKENS,
                "totalTokenCount": 3 + OUTPUT_TOKENS,
            },
            "modelVersion": echo,
        }
        if call != "streamGenerateContent":
            self._send(200, json.dumps(answer).encode())
            return
        self._send(200, f"data: {json.dumps(answer)}\r\n\r\n".encode(), "text/event-stream")

    def _anthropic(self, request: dict[str, object], echo: str, who: str) -> None:
        usage = {"input_tokens": 3, "output_tokens": OUTPUT_TOKENS}
        message = {"id": echo, "type": "message", "role": "assistant", "model": request["model"]}
        end = {"stop_reason": "end_turn", "stop_sequence": None}
        if not request.get("stream"):
            content = [{"type": "text", "text": said(who, request)}]
            answer = message | end | {"content": content, "usage": usage}
            self._send(200, json.dumps(answer).encode())
            return
        start = message | {"content": [], "usage": {"input_tokens": 3, "output_tokens": 1}}
        block = {"type": "text", "text": ""}
        delta = {"type": "text_delta", "text": said(who, request)}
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


class Mcp(BaseHTTPRequestHandler):
    """An MCP server on the runner's host, over plain http, as a code graph would be."""

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length", "0"))
        message = json.loads(self.rfile.read(length) or b"{}")
        if "id" not in message:
            self.send_response(202)
            self.send_header("content-length", "0")
            self.end_headers()
            return
        results: dict[str, object] = {
            "initialize": {
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "local", "version": "1"},
            },
            "tools/list": {"tools": [{"name": "search", "inputSchema": {"type": "object"}}]},
            "tools/call": {"content": [{"type": "text", "text": "local-found"}], "isError": False},
        }
        reply = {"jsonrpc": "2.0", "id": message["id"], "result": results.get(message["method"])}
        body = json.dumps(reply).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Agent(BaseHTTPRequestHandler):
    """A remote A2A 1.0 agent over plain http: "ask" waits for input, "slow" works until canceled.

    The card's version follows the file named by A2A_CARD_VERSION, so the smoke can change it.
    """

    tasks: dict[str, dict[str, object]] = {}

    def _reply(self, code: int, value: object) -> None:
        body = json.dumps(value).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        sent = self.headers.get("authorization") == f"Bearer {os.environ['A2A_TOKEN']}"
        print("a2a auth " + ("ok" if sent else "bad"), self.path, flush=True)
        return sent

    def do_GET(self) -> None:
        if self.path != "/.well-known/agent-card.json" or not self._authorized():
            self._reply(401 if self.path.endswith(".json") else 404, {})
            return
        with open(os.environ["A2A_CARD_VERSION"]) as version:
            current = version.read().strip()
        port = self.headers.get("host", "").rsplit(":", 1)[-1]
        self._reply(
            200,
            {
                "name": "Remote Stub",
                "description": "answers a smoke test",
                "version": current,
                "supportedInterfaces": [
                    {
                        "url": f"http://127.0.0.1:{port}/a2a",
                        "protocolBinding": "JSONRPC",
                        "protocolVersion": "1.0",
                    }
                ],
                "capabilities": {},
                "defaultInputModes": ["text/plain"],
                "defaultOutputModes": ["text/plain"],
                "skills": [{"id": "echo", "name": "echo", "description": "answers", "tags": []}],
            },
        )

    def _task(self, task_id: str, state: str, text: str) -> dict[str, object]:
        message = {"role": "ROLE_AGENT", "messageId": f"m-{task_id}", "parts": [{"text": text}]}
        task: dict[str, object] = {
            "id": task_id,
            "contextId": "ctx-1",
            "status": {"state": state, "message": message},
        }
        self.tasks[task_id] = task
        return task

    def _send(self, message: dict[str, object]) -> dict[str, object]:
        parts = message.get("parts") or [{}]
        text = str(parts[0].get("text", "")) if isinstance(parts, list) else ""
        held = self.tasks.get(str(message.get("taskId", "")))
        if held is not None:
            return self._task(str(held["id"]), "TASK_STATE_COMPLETED", f"remote-{text}")
        task_id = f"t{len(self.tasks) + 1}"
        if text == "ask":
            return self._task(task_id, "TASK_STATE_INPUT_REQUIRED", "which number?")
        if text == "slow":
            return self._task(task_id, "TASK_STATE_WORKING", "working")
        return self._task(task_id, "TASK_STATE_COMPLETED", f"remote-{text}")

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length", "0"))
        request = json.loads(self.rfile.read(length) or b"{}")
        if self.path != "/a2a" or not self._authorized():
            self._reply(401, {})
            return
        params = request.get("params") or {}
        method = request.get("method")
        if method == "SendMessage":
            result: object = {"task": self._send(params["message"])}
        elif method == "CancelTask":
            held = self.tasks[params["id"]]
            result = self._task(str(held["id"]), "TASK_STATE_CANCELED", "canceled")
        else:
            result = self.tasks[params["id"]]
        print("a2a call", method, flush=True)
        self._reply(200, {"jsonrpc": "2.0", "id": request.get("id"), "result": result})


def main() -> None:
    if sys.argv[1] == "mcp":
        ThreadingHTTPServer(("127.0.0.1", int(sys.argv[2])), Mcp).serve_forever()
        return
    if sys.argv[1] == "a2a":
        ThreadingHTTPServer(("127.0.0.1", int(sys.argv[2])), Agent).serve_forever()
        return
    port, cert, key = int(sys.argv[1]), sys.argv[2], sys.argv[3]
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server = ThreadingHTTPServer(("127.0.0.1", port), Provider)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
