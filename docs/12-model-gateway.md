# 12 — Model Gateway

## Prompt

The VM has no network, and an agent needs its model before it can ask for
anything else. Give every Run a model gateway on its runner: the agent talks
plain HTTP to a local port, the runner talks HTTPS to the provider with the
provider's key, and the key never enters the VM. Any agent that takes a base
URL works, whichever vendor made it.

## Transport

Every Run has a model policy ([03](03-api-design.md#policies)), so every VM
gets a vsock device, and each guest connection is its own vsock stream to the
runner:

```text
agent -> 127.0.0.1:4000 -> socat -> vsock host:<port> -> runner
```

The runner picks a random guest CID from 1000 to 2^31 - 1, keeps it in
`vm.json` and gives it to the guest as `model_port` in the session
parameters; the port is the CID. The runner listens on that port for as
long as the VM runs, and after a restart it listens there again. A
connection from any other CID, such as another VM or a host process, is
refused and written as `model_rejected`.

The guest side has no logic. `naos-model` runs `socat` with `fork`, so
parallel calls of the agent are parallel connections. Every connection
carries one request, and every answer carries `Connection: close`. A Run
has at most 8 connections open at once; one more gets 503 before anything
is read, and is not audited. A request has 30 seconds to arrive whole, or
gets 408. A client that closes before the answer drops the provider call;
one that closes during a stream ends the relay.

The runner listens on the vsock port that equals the guest's CID. When that
port cannot be bound, another process may hold it and would take the
guest's model calls, so the Run fails and its VM is stopped.

QEMU opens `/dev/vhost-vsock` as the runner's user, and the runner checks
that it can before it starts such a Run. A host where the user lacks access
follows [host/vhost-vsock.md](host/vhost-vsock.md). What vsock and that
access cost the host is in
[01](01-security-model.md#host-risks).

A virtio-serial port was tried first and dropped: it is one byte stream
with no connection boundaries, and the `VSERPORT_CHANGE` events that could
mark them are limited to one per second per port by QEMU, which merges a
close and the next open.

## Routes

| Request | Dialect | Answer |
|---|---|---|
| `POST /v1/chat/completions` | openai | the provider's answer |
| `POST /v1/responses` | openai | the provider's answer; `gemini` providers have no such API and are not reached |
| `GET /v1/models` | openai | the models of the openai providers, built from the policy |
| `POST /v1/messages` | anthropic | the provider's answer |
| `POST /v1beta/models/MODEL:generateContent`, `:streamGenerateContent?alt=sse`, `:countTokens` | gemini | the answer of a `gemini` provider in Google's own API, which Gemini CLI speaks |
| anything else | - | 404 |

The request's `model`, or `MODEL` in the path of Google's API, picks exactly
one provider, and that provider's `api` must match the path. Any other model
gets 404 with `model_not_found`, or `NOT_FOUND` in Google's error format,
which every path under `/v1beta/` gets. A
request needs `Content-Length`; `Transfer-Encoding` or a missing length gets
411, a body over 32 MiB gets 413, a head over 64 KiB gets 431, and
`Expect: 100-continue` is answered. Once the head is read, a body whose
estimate the input budget can no longer take, or a spent output budget, gets
429 before the body is read. A query string such as `beta=true` is
passed on when it is at most 256 characters of letters, digits and `_=&.-`.
Google's API takes no query but `alt=sse`, which `:streamGenerateContent`
needs: without it the stream is one JSON array the gateway could not meter.

## Allowed requests

A provider can do more than run a model. It can fetch pages, search the web,
call MCP servers, download an image from a URL, resume stored objects or
switch to another model. The guest writes the request, so each of these would
take data past the Run's network policy and its list of models. The gateway
therefore passes only what it knows, and refuses the rest with 400 and the
category `feature` before the request reaches the provider or uses its rate
or budget. An unknown field, tool, content block or input item is refused
too, so a new provider feature stays off until `model/shape.rs` allows it.

| Part | Allowed |
|---|---|
| Fields of the request | those that shape the answer; not `mcp_servers`, `fallbacks`, `container`, `thread`, `web_search_options`, `extra_body`, `prompt`, `conversation`, `previous_response_id` or an unknown field, unless it is null |
| `tools` | tools the agent runs: no type or `custom` for anthropic, `function` and `custom` for the others. On `/v1/responses` also a `namespace`, whose tools follow the same rule, and a `tool_search` with `execution` `client`, which the agent runs. `tool_choice` follows |
| Tools added in a conversation | a `tool_addition` block, also in the `tool_changes` of a `compaction` block, and on `/v1/responses` the `additional_tools` and `tool_search_output` items follow the rule of `tools`. Tool search items need `execution` `client` |
| Messages between agents | an `agent_message` item holds what a message can and `encrypted_content`, which only the provider reads |
| Images and files | bytes carried in the request: `base64`, `text` or a `data:` URL. Any other URL and any file id are refused, also inside a tool result or a document |
| Stored items | `item_reference`, with or without its type, is refused |
| Google's API | `contents`, `systemInstruction`, `tools`, `toolConfig`, `generationConfig` and `safetySettings`. A tool holds `functionDeclarations` only, so `googleSearch`, `urlContext`, `codeExecution` and the other tools Google runs are refused. A part is text, a thought, inline data, a function call or a function response, whose own parts hold inline data only; `fileData`, `cachedContent` and any field in snake case are refused |

Tool schemas and the input of a tool call are data and are not checked. The
gateway rebuilds the body from what it checked, so a repeated JSON key cannot
hide another value. A model that always searches the web is chosen by the
policy's `models`, and the gateway cannot tell it from another.

`provider_tools` grants tools the provider runs: `web_search` and `web_fetch`
for `anthropic`, `web_search` on `/v1/responses` for `openai`, none for
`gemini`, in either API. Gemini CLI's web search therefore fails at the
gateway. Such a tool reaches the internet past the Run's network policy, so
grant it only to a Run whose data may leave. Claude Code's web search needs
the grant. `mcp_servers` cannot be granted: use the
[MCP gate](08-mcp-gate.md).

## Policy

The `model` policy is named by `spec.model.policy`, and the API resolves it
like the others ([03](03-api-design.md#policies)):

```json
{
  "providers": [
    {
      "name": "alpha",
      "api": "openai",
      "url": "https://api.example.com",
      "credential": "alpha-key",
      "models": ["alpha-mini"],
      "timeout_seconds": 600,
      "max_requests_per_minute": 60
    }
  ],
  "max_input_tokens": 2000000,
  "max_output_tokens": 200000
}
```

| Field | Rule |
|---|---|
| `name` | `^[a-z0-9][a-z0-9-]{0,31}$`, unique |
| `api` | `openai`, `anthropic` or `gemini`; `gemini` is called in the openai format, with `/v1` dropped from the path, so its `url` is `https://generativelanguage.googleapis.com/v1beta/openai`. Google's own API goes to the `url` without its trailing `/openai`, followed by `/models/MODEL:CALL` |
| `url` | the rules of [08](08-mcp-gate.md#external-servers); the request path is appended to it, without its `/v1` when the url ends in a version of its own such as `/v1`, `/v4` or `/v1beta` |
| `credential` | the name of a secret, required |
| `models` | 1 to 64 exact names; one model belongs to one provider |
| `timeout_seconds` | 1 to 900, default 600; it bounds the whole call, stream included |
| `max_requests_per_minute` | 1 to 600, default 60 |
| `provider_tools` | optional, `web_search` or `web_fetch` as in [Allowed requests](#allowed-requests), default none; left out of the stored document when empty |
| `subscription` | optional, `true` for Claude Code on a Claude subscription ([Subscription](#subscription)); only for an anthropic provider at `https://api.anthropic.com`, at most one per policy, and left out of the stored document when `false` |
| `max_input_tokens`, `max_output_tokens` | the budget of the whole Run, required |
| `start` | optional, the model each agent starts on ([Start model](#start-model)); left out of the stored document when empty |

Each provider gets its own network gate that allows https to its host and
nothing else ([06](06-network-gate.md)).

### Start model

The API stores providers and their models sorted by name, so the order of a
form is lost. `start` names the model an agent starts on instead, for example
`{"codex": "alpha-mini", "claude": "beta-pro"}`; an agent left out starts on
the first model of an api it speaks.

- Each key is an agent a Run can choose, and each model is served by a
  provider of the policy, otherwise 422. The keys are stored sorted.
- At `POST /runs` the provider of the start model of the Run's agent must
  speak one of the agent's `apis`, as the manifest of the image states them
  ([03](03-api-design.md#agents-of-an-image)); otherwise 422. Codex speaks
  `openai` only, Gemini CLI `gemini` only and Claude Code `anthropic` only.
- The runner puts the start model of the Run's agent first, so the agent
  starts on it; Claude Code gets it as `ANTHROPIC_MODEL`
  ([05](05-vm-and-qemu.md#start-model)). Without one, the first model the
  agent speaks takes its place.

### GLM and DeepSeek

These URLs come from the providers' docs as of 2026-12, not from calls with a
real key. OpenCode, Pi and Kimi Code use either api; Codex needs a responses
URL.

| Provider | `api` | `url` | Models, for example |
|---|---|---|---|
| GLM Coding Plan, chat | `openai` | `https://api.z.ai/api/coding/paas/v4` | `glm-5.4`, `glm-5.3`, `glm-5.3-flash` |
| GLM Coding Plan, responses | `openai` | `https://api.z.ai/api/v1` | the same |
| GLM Coding Plan, messages | `anthropic` | `https://api.z.ai/api/anthropic` | the same |
| DeepSeek, messages | `anthropic` | `https://api.deepseek.com/anthropic` | `deepseek-flash`, `deepseek-v4-pro` |

- Z.ai's docs name only a Bearer token, so whether its messages endpoint takes
  the gateway's `x-api-key` is unchecked; the chat endpoint takes Bearer. They
  limit the plan to the tools and environments they list, which include
  OpenCode, Pi, Codex, Claude Code and Goose, and say nothing about a gateway
  of one's own.
- DeepSeek takes `x-api-key`. Its docs give its OpenAI format as
  `https://api.deepseek.com/chat/completions`, a path without `/v1` the
  gateway cannot build, so use its messages endpoint. It refuses a tool of
  type `custom` and an image in an assistant message, and ignores
  `cache_control`.

## Credentials

- The API issues each provider's `credential` with the Run's other
  credentials ([03](03-api-design.md#leases)). The secrets MCP never lists or
  returns them.
- The gateway forwards only `content-type`, `accept`, `anthropic-version`,
  `anthropic-beta` and `x-openai-internal-codex-responses-lite`, which Codex
  sends with `additional_tools`, and only the first two to Google's API, so
  every auth header the agent sent is dropped. It sets
  `Authorization: Bearer` for openai and for gemini in the openai format,
  `x-goog-api-key` for Google's own API and `x-api-key` for anthropic,
  each with the value trimmed of surrounding whitespace, such as the newline
  a pasted key ends in.
- A missing or expired credential refuses the call before anything leaves
  the host.
- A [subscription](#subscription) is the one exception: there the gateway
  passes on the agent's `Authorization` instead of setting a key.
- Every byte of an answer passes a redactor that replaces the key with
  `<redacted>`, including a key split across two chunks, and so do the
  `content-type`, `request-id` and `x-request-id` headers it passes back.

### Subscription

A provider with `subscription: true` serves Claude Code on a Claude
subscription. Its `credential` is a token from `claude setup-token`, and the
Run's agent holds it as well.

- The API takes it only with the harness `claude`, and only when the secret
  has a mount path. The secret alone decides that it is a file in the VM:
  the runner mounts the token there with no grant of the mcp policy
  ([08](08-mcp-gate.md#mounted-files)), which may still grant it as the one
  credential of naos it may grant.
- A refusal answers a code and an error id only
  ([03](03-api-design.md#policies)), and the web
  shows its own sentence with that id.
- In the image, `claude` reads the mounted file into
  `CLAUDE_CODE_OAUTH_TOKEN` and drops the placeholder key, for that process
  only ([05](05-vm-and-qemu.md#agent)). Claude Code then sends
  `Authorization: Bearer` and Anthropic's OAuth beta in `anthropic-beta`.
- The gateway passes the call on only when that header is exactly
  `Bearer <token>` of this Run, compared in constant time, and only to
  `api.anthropic.com`; any other value is 401 before anything leaves the host.
  It sets no `x-api-key`, and models, budget, rate, the allowed requests and
  the redactor apply as for any provider.
- In the web, an anthropic provider picks the access `subscription`, the
  credential list then offers only mounted secrets beside `+ New secret`, and
  the policy view tags it and shows its token as mounted
  ([10](10-web-ui.md)).
- Every Run on one subscription, and every other session of its owner, share
  its limits; the budget of naos stays per Run. A `.credentials.json` login is
  not supported: separate copies cannot share a refresh, and neither the
  mount nor the gateway can refresh it.
- The steps in the web are in
  [Run Claude Code](agents/claude-code.md#on-a-subscription).
- Anthropic's terms say developers may not collect, store or intermediate
  Claude.ai credentials. Use your own token for your own Runs, and ask
  Anthropic before you offer this to anyone else.

## Budget and rate

Usage comes from the provider's answer: `usage` of a JSON answer, the final
chunk of an openai stream, `response.completed` of a responses stream and
`message_start` and `message_delta` of an anthropic stream, and
`usageMetadata` of Google's answer and of each event of its stream. Anthropic
cache tokens count as input. Google's input is `promptTokenCount`, which
holds its cached tokens, and `toolUsePromptTokenCount`; its output is
`candidatesTokenCount` and `thoughtsTokenCount`. The gateway sets `stream_options.include_usage` on
every `/v1/chat/completions` stream, since without it the stream reports no
usage; a responses stream always reports it.

Each Run books its usage against its own budget, so one Run never spends
another's. Before a call goes out, it holds an input estimate (a quarter of
its body size) and its output ceiling against the budget, under one lock with
what calls in flight already hold, so parallel calls cannot pass the budget
together. Every token limit field the API reads (`max_completion_tokens` and
`max_tokens` on chat, `max_tokens` on messages, `max_output_tokens` on
responses, `generationConfig.maxOutputTokens` in Google's API) is cut to the
output left; a limit that is not an unsigned integer
or one the API does not read is 400, and a call naming none holds 4096. A
call the guest leaves before its usage is read books at least what it held,
since the provider may bill it. A call can still overshoot by the input its
estimate missed. The budget and the rate
window live in the runner's memory, and a restart of the runner starts them
afresh. Both are listed in [01](01-security-model.md#host-risks).

## Live changes

An operator changes the `model` policy of a STARTED Run through the API
([03](03-api-design.md#changing-a-policy-of-a-started-run)), and the desired
state then carries the new document. The runner hands it to the Run's gateway
on its next reconcile pass and writes `model_policy_configured` once the
gateway holds it:

- The gateway swaps the providers and the budget whole. A call takes them
  once, when it is routed, so the swap falls between two calls and a call or
  stream in flight ends under the policy it started with.
- A model that was added answers the next call, and one that was taken away
  is refused with 404 from the next call on.
- The tokens the Run spent stay spent; only the limits come from the new
  document. A provider the document names unchanged keeps its rate window.
- The key of a provider that was taken away leaves the runner with the swap,
  and the API stops issuing it.
- A document the runner cannot read grants nothing: every call is refused
  until a readable document arrives, and the reconcile pass reports the error.

```bash
curl -fsS "$api/api/v1/runs/$run/policies" -d '{"kind": "model", "document": {"providers": [{"name": "alpha", "api": "openai", "url": "https://api.example.com", "credential": "alpha-key", "models": ["alpha-mini"]}], "max_input_tokens": 2000000, "max_output_tokens": 200000}}'
```

## Failure behavior

Every refusal is in the error shape of the dialect of the path: openai
`{"error": {"message", "type", "code"}}`, anthropic
`{"type": "error", "error": {"type", "message"}}`.

| Outcome | Status |
|---|---|
| unknown path | 404 |
| model outside the policy, or on a provider of the other dialect | 404 |
| body that is not a JSON object, or without `model` | 400 |
| budget spent, rate reached | 429 |
| missing or expired credential | 502 |
| provider unreachable or refused by its network gate | 502 |
| provider slower than `timeout_seconds` | 504 |
| provider error status | passed on, redacted |
| stream that breaks midway | what was already received, a blank line closing a cut event, an `error` event in the dialect's stream shape, then the end of the body |

A failure is never retried and never sent to another provider.

## Audit

The gateway writes to the `audit` target ([11](11-observability.md)):

| Event | Fields |
|---|---|
| `model_policy_configured` | `run_id` |
| `model_attached` | `run_id` |
| `model_rejected` | `run_id`, `reason` |
| `model_call` | `run_id`, `provider`, `model`, `input_tokens`, `output_tokens`, `decision`, `duration_ms`, `category` |

`model_rejected` is a request the framing refused or a connection from another CID. `provider` is `naos` for
the model list and `unknown` before a model is routed. `model` is `none`
when the request named none, and `invalid` when the name is not a model name.
`decision` is `allow` or `deny`. `category` is `none`, `invalid`, `denied`,
`feature`, `budget`, `rate`, `credential`, `timeout`, `provider` or `aborted`. Prompts,
completions and keys are never logged.

## Smoke build

The network gate refuses loopback, so `make smoke` builds the runner with the
cargo feature `smoke-stubs`. With it, the gateway resolves every provider
host to `127.0.0.1` and trusts the CA in `NAOS_AGENT_SMOKE_CA_FILE`. The
image download does the same for the one name `images.example.com`. The
feature weakens the gate and is off in every other build
([01](01-security-model.md#host-risks)).

By default the smoke test downloads the released agents image. To test a
change in `images/agents/`, build the image and name the file: the runner still
downloads it, from the stub, and checks its digest.

```bash
NAOS_SMOKE_IMAGE=build/agents/naos-agents-0.0.0.qcow2 make smoke
```

## Acceptance

The tests in `packages/runner/src/libs/model/tests.rs` verify that:

- each dialect reaches its provider with the provider's key and no header of
  the agent's;
- an unknown path, a model outside the policy and a dialect mismatch never
  reach a provider;
- a spent budget and a reached rate are 429 in each dialect, and one Run
  never spends another's budget;
- parallel calls hold no more input than the budget, every limit field is
  cut, a fractional or foreign one is refused, and a call or stream the guest
  leaves early books what it held and leaves nothing reserved;
- provider-run tools, MCP servers, other models, stored objects and URLs
  never reach a provider, at any depth of a request, unknown fields and types
  included; what the agents send still does; a granted tool passes only for
  its provider and API;
- a missing or expired credential never reaches the provider;
- a subscription passes on exactly the token the guest holds, with no key,
  refuses any other value with 401, and is only an anthropic provider at
  `api.anthropic.com`;
- a provider error is passed on once, a slow provider times out, and an
  echoed key is redacted, also across chunks;
- usage is read from both event streams;
- `/v1/responses` reaches an openai provider and books its usage from the
  answer and from its event stream, and a gemini model on it is 404 without
  reaching a provider;
- Google's API reaches only a gemini provider, with `x-goog-api-key` and
  nothing else of the guest's headers, books `usageMetadata`, cuts
  `maxOutputTokens`, and refuses other paths, calls, queries, Google's own
  tools, file URIs and stored content; what Gemini CLI sends passes;
- a stream the provider cuts ends with an `error` event the client can read,
  in each dialect, and a refused request is answered in its dialect's format;
- over a connection, a request is answered and the connection ends,
  connections are served side by side, malformed requests are refused, and a
  client that leaves before or during the answer ends the call; a connection
  past the cap is 503 at once, a request that does not arrive in time is 408,
  and a body past the input budget is 429 before it is read;
- a changed policy applies from the next call, keeps the tokens spent and the
  rate window of an unchanged provider, and lets go of a removed key; a
  stream in flight ends under the policy it started with; a document the
  runner cannot read grants nothing.

`sync_swaps_a_changed_model_policy_and_lets_go_of_a_removed_key` in
`packages/runner/src/libs/runtime/tests.rs` checks the same through a
reconcile pass, and `test_a_started_run_takes_another_model_policy` in
`packages/api/tests/test_run_policies.py` the API side.

The API tests in `packages/api/tests/test_model.py`,
`test_runner_lifecycle.py`, `test_secrets.py` and `test_audit.py` cover the
policy, the credential issue and the audit schema.

The smoke test runs a stub provider of each dialect over https, calls both
through the gateway from the guest, and is refused a model outside the policy
and a call past the budget. It then edits the `model` policy of the started
Run: a model added to it answers, a removed one is refused, and the stored
policy given back finds the budget already spent. It fails when a provider key shows up in a log,
the audit or the console log.

```bash
make test
make smoke
```
