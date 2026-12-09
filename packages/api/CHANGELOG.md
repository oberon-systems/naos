## naos-api-0.4.0 (2026-12-09)

### Breaking Changes

- **api**: NAOS_OPERATOR_TOKEN_SHA256 and the bearer login are gone. Log in at /auth/login as admin with the password admin and change it; naos-api sign takes --user and --password-file.

### Features

- **api**: register an image from the command line
- **api**: say when a user's password was last set
- **api**: name the user behind an operator event in the audit reads
- **api**: manage users and groups and check a feature on every change
- **api**: log in as a named user with a password instead of the operator token
- **api**: keep the console an image states and hand it to the runner
- **mcp**: list the tools of a server and edit the rules as json
- **runner**: wake the runner when its runs change
- **api**: mount the subscription token by its secret alone
- **api**: keep the agents of an image and a start model per agent
- **mcp**: reach MCP servers on the runner's host over plain http
- **model**: run Claude Code on a subscription
- **harness**: add Codex and Kimi Code
- **harness**: choose the agent of a run
- **runner**: mount granted secrets in the VM from memory
- **api**: let a secret name the guest path it is mounted at
- **api**: encrypt every stored secret

### Bug Fixes

- **mcp**: show the tool suggestions and send pasted keys
- **runner**: keep the cached images across restarts
- **model**: refuse what makes the provider act for the guest

## naos-api-0.3.0 (2026-11-29)

### Features

- **api**: sign operator requests with short-lived credentials

### Bug Fixes

- **api**: page the policy and MCP server lists
- **merge**: back up a host FIFO, bound the content viewer and its ranges
- **api**: harden host rules, caching and redirects of the API
- **api**: end a credential renewal chain twelve hours after its token login
- **api**: verify an operator signature over the raw path and query
- **api**: refuse a NUL anywhere in a request as invalid
- **web**: answer a form error for nested MCP arguments and read only a decimal rule
- **api**: end an open operator console with its credential
- **api**: bound every console queue against empty frames and a runner that stops reading
- **api**: send the sign command's token only to an https or loopback api
- **audit**: refuse an invalid runner event alone instead of its whole batch
- **api**: lock the policy row against a concurrent delete
- **api**: store image sizes as bigint
- **api**: document the string detail of a 422
- **api**: bound integer inputs by their column range
- **api**: limit request bodies and size-check mcp constraints first
- **api**: bound the mcp gate's budget read
- **runner**: send error codes and ids instead of error text
- **api**: answer internal errors with an error id
- **api**: answer request validation errors without their input
- **api**: settle a content ask only from the runner it went to
- **api**: hold runners to a live lease
- **api**: bound the console queues and frames
- **api**: hide bound values in database errors
- **api**: keep naos credentials out of mcp secret grants
- **api**: type the gate queries for SQLAlchemy 2.1

### Build

- **ci**: pin the release's database, cache and BuildKit frontend by digest

## naos-api-0.2.0 (2026-10-15)

### Features

- **api**: broker entry content to the runner
- **api**: group mcp calls by server, tool and minute
- **api**: group model calls by model and minute
- **api**: delete finished runs
- **api**: accept gemini as a provider api
- **api**: delete a policy and check model credentials
- **api**: delete an image no open run boots
- **api**: count what the shell gate decided for a run
- **api**: show the runs and calls of an mcp server
- **api**: count what the network gate decided for a run
- **api**: change the model policy of a started run
- **api**: change the network policy of a started run
- **api**: change the shell policy of a started run
- **api**: change the policy of a started run
- **api**: grant secrets to the agent by rule
- **api**: turn the mcp policy into rules
- **api**: show the mcp entries a run holds
- **api**: add the mcp server registry
- **api**: count the model calls of a run from the audit
- **api**: let alembic own the database schema
- **api**: resolve model policies and issue provider keys with the Run
- **api**: list, rotate, re-date and delete secrets and show who uses them
- **api**: search policies and count the profiles and runs that use each
- **api**: state when events arrived, count refusals and summarize the trail
- **api**: delete profiles and count the runs copied from each
- **api**: state image facts and count the runs booting each image
- **api**: revoke, drain and place runners for an operator
- **api**: record where a run waits and which slot takes it
- **api**: stamp each line of the console log with its time
- **api**: carry a live console between the runner and the terminals
- **api**: carry the console size a viewer asks for
- **api**: broker a read-only console attach
- **api**: show the profile and lease a run holds
- **api**: keep profiles and pin a run to a runner
- **api**: read the runs and runners an operator screen shows
- **api**: list the runners for an operator

### Bug Fixes

- **api**: name policies in refusals
- **api**: refuse an unknown api, not gemini, in the model test
- **api**: count model denials in the audit summary
- **console**: hand the keyboard to the terminal the operator acted on
- **api**: keep the text and not the screen
- **api**: take an empty console report
- **api**: declare the transitions dependency

### Refactor

- **common**: drop the empty package
- **api**: drop sqlalchemy imports again
- **api**: drop the console logs nobody could read

### Build

- **api**: test two runs on one runner

## naos-api-0.1.0 (2026-09-20)

### Features

- **api**: record audit events and take the runner's own
- **api**: store the collected diff and take merge decisions
- **mcp**: proxy external mcp servers through the broker
- **shell**: add the per-Run shell gate
- **network**: add the per-Run network gate
- **images**: register image urls, agent downloads them itself
- **api**: add image catalog and fs image store
- **runner**: add runner registration, leases and reconciliation
- **api**: add run domain with lifecycle and policy snapshots
- **packages**: add api and runner skeletons with fail-closed stubs

### Bug Fixes

- **mcp**: hand credentials to the first start and sync running vms

### Refactor

- **api**: rename tasks to runs in the model, routes and audit events
- **api**: narrow settings, plain sql, tasks and policies
- **api**: drop sqlalchemy imports and sqlite lock-in

### Build

- **cz**: version every package from its own config
- **ci**: release every package from its own tag
- **repo**: bootstrap tooling and component layout

### Documentation

- **packages**: give api and web a page of their own
