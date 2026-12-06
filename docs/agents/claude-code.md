# Run Claude Code

This runbook starts [Claude Code](https://docs.anthropic.com/en/docs/claude-code)
in a naos Run, from an empty stack to an agent at work, all in the web ui. Claude
Code reaches Anthropic either with an API key or on a Claude subscription (Pro
or Max); pick one and follow its section, then start the Run. The other agents
follow the same steps with a provider of the api they speak.

- [Before you start](#before-you-start)
- [Give the agent a workspace](#give-the-agent-a-workspace)
- [On an API key](#on-an-api-key)
- [On a subscription](#on-a-subscription)
- [Start the Run](#start-the-run)
- [Work with the agent](#work-with-the-agent)
- [Check that it works](#check-that-it-works)
- [Known issues](#known-issues)

## Before you start

- The stack and a runner are installed ([13](../13-install.md)), and the
  runner shows as `live` under `Runners`.
- Under `Images`, the image opens on its `Agents` tab with `claude` as
  `IN IMAGE`. The installer registers the image with its agents manifest; an
  image registered without one states no agent, and the new-run dialog then
  offers every agent naos knows.
- The values below are placeholders: `anthropic-key`, `claude-token` and
  `/srv/alpha` stand for your own names and paths.

## Give the agent a workspace

A workspace is the host directory the agent works in, at `/naos/<name>` in the
VM. It must sit under a directory the stack was installed with in
`--mount-roots`. A Run without one starts too, with nothing to work on.

1. `Policies`, `New policy`, `Kind` `Mount`.
2. `Name`: `mount_alpha`.
3. `WORKSPACE`, `Host path`: `/srv/alpha`. `Mode`: `rw` lets the agent change
   a copy whose changes are merged back ([09](../09-overlay-and-merge.md)),
   `ro` only lets it read.
4. `Create policy`.

## On an API key

The key stays on the host: the agent holds a placeholder, and the model
gateway sets the real key on each call ([12](../12-model-gateway.md#credentials)).

### Store the key

1. `Secrets`, `New secret`.
2. `Name`: `anthropic-key`. `Value`: the key from the
   [Anthropic Console](https://console.anthropic.com/settings/keys).
3. `Expires`: the default is `7d`; pick `30d` or `never` for a key you rotate
   by hand. `never` asks to confirm.
4. `Mount`: `no`.
5. `Create secret`.

### Write the model policy

1. `Policies`, `New policy`, `Kind` `Model`.
2. `Name`: `model_alpha`.
3. `PROVIDERS`: `API` `anthropic`; the name and `URL`
   `https://api.anthropic.com` fill in.
4. `Models`: pick from the list or type, for example `claude-sonnet-5-5`.
5. `Access`: `api key`. `Credential`: `anthropic-key`.
6. `START MODELS`: on the row of Claude Code, pick the model it starts on, or
   leave `first model`, the first model of `anthropic`.
7. `BUDGET`: the input and output tokens the whole Run may spend.
8. `Create policy`.

## On a subscription

A subscription signs Claude Code in with a token of your Claude account
([12](../12-model-gateway.md#subscription)). Two things set it up: the secret's
Mount puts the token in the VM as a file, and the model policy's Access says
Claude Code uses it itself. No mcp policy takes part. The gateway passes a call
on only with the token of that Run, and only to `api.anthropic.com`.

- Every Run on one subscription, and your own Claude sessions, share its
  limits. The token budget of naos stays per Run.
- Anthropic's terms forbid collecting or intermediating Claude.ai
  credentials: use your own token for your own Runs only.

### Get the token

Run this on your own machine, not in a VM. It opens a browser to sign in to
the Claude account with the subscription and prints a long-lived token,
which starts with `sk-ant-oat01-`.

```bash
npm install -g @anthropic-ai/claude-code
claude setup-token
```

Copy the token at once: it is not shown again. The `/login` session in
`~/.claude/.credentials.json` does not work here: its access token lasts hours
and each refresh revokes the copies, while the mount is read-only.

### Store the token

1. `Secrets`, `New secret`.
2. `Name`: `claude-token`. `Value`: the token.
3. `Expires`: `never`, since the token lasts about a year; `never` asks to
   confirm.
4. `Mount`: `yes`. The path fills in as `/run/secrets/claude-token`; another
   one under `/run/secrets` or `/home/naos` works too, except over `.claude`,
   `.config` and the other settings there.
5. `Create secret`.

The model policy form also opens this form with Mount on, from `+ New secret`
beside its credential list.

### Write the model policy

Follow [Write the model policy](#write-the-model-policy) of the API key, with
two changes:

- `Access`: `subscription`. A policy holds at most one such provider, and only
  for `https://api.anthropic.com`.
- `Credential`: `claude-token`. With `subscription` the list offers only
  secrets with Mount.

## Start the Run

1. `New Run`, then `Create new profile`, or pick a profile to edit, and
   `Next: configure`.
2. `Image & runtime`: the image, the runner or `auto` (any live runner),
   CPU, memory, disk, `Agent` `claude` and `Timeout` in seconds.
3. `Policies`: `Mounts` `mount_alpha` and `Model` `model_alpha`. Model is the
   one policy a Run needs; a subscription needs no MCP policy.
4. `Merge`: `ask` holds the changes for your approval, `always` merges them
   when collected, `never` keeps them out of the workspace.
5. `Next: save & run`, name the profile, then `Save & run`.

The profile keeps everything but the image and the runner, so the next Run is
one pick away. A Run copies its profile and never changes with it.

## Work with the agent

Claude Code runs in a tmux session of the VM, started in the workspace.

- In the web: the Run's `Terminal` tab.
- On the runner host:

  ```bash
  naos-runner console <run-id>
  ```

Every attach goes through the api and lands in the audit. `Stop run` ends the
Run; with `rw` and `Merge` `ask`, it waits in `WAITING_MERGE`, and `Review`
in the Runs list opens its changes for your approval.

## Check that it works

- `Gates`, `Model`: the calls to `anthropic`, allowed, and the tokens against
  the budget.
- On a subscription, `Secrets`, `claude-token`: the Run is listed under
  `RUNS`, and the filter `Issued` shows `secret_mounted` for it.
- In the terminal, `claude` answers a prompt without asking to log in.

## Known issues

### The Run is refused

- Symptom: `Save & run` shows a sentence and an error id, for example
  `Not started: the subscription token of the model policy has no Mount.`
  The API log holds the details under that id.
- Trigger: the Mount of `claude-token` was turned off after the policy was
  written; a subscription policy on an agent other than `claude`; or the mcp
  policy grants a key naos uses itself.
- Fix: turn the Mount on under `Secrets`, keep `Agent` `claude`, or drop that
  grant, as the sentence says.

### Claude Code asks to log in on a subscription

- Symptom: `claude` shows its login screen; no `secret_mounted` for the Run.
- Trigger: the token expired in naos, or the Mount changed after the VM
  started.
- Fix: start a new Run. An expired token is replaced under `Secrets`,
  `Rotate`, with a new value from `claude setup-token`.

### Calls fail with 401 or an expired credential

- Symptom: `Gates`, `Model` lists refused calls; Claude Code reports an auth
  error.
- Trigger: the key or token expired in naos, or was revoked at Anthropic.
- Fix: `Secrets`, the secret, `Rotate` with a new value, and set its expiry
  again if it lapsed.

### Claude Code cannot connect to Anthropic services

- Symptom: on a subscription, `claude` stops at
  `Unable to connect to Anthropic services` with `EAI_AGAIN`.
- Trigger: an image before 0.6.1. Its first-run onboarding checks
  `api.anthropic.com` directly, past the gateway, and the VM has no DNS.
- Fix: use image 0.6.1 or later. On an older one, mark the onboarding done in
  the Run's terminal, then start `claude` again:

  ```bash
  node -e 'const fs=require("fs"),f=require("os").homedir()+"/.claude.json",j=JSON.parse(fs.readFileSync(f));j.hasCompletedOnboarding=true;fs.writeFileSync(f,JSON.stringify(j,null,2))'
  claude
  ```
