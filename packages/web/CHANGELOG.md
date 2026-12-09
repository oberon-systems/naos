## naos-web-0.4.0 (2026-12-09)

### Breaking Changes

- **web**: NAOS_WEB_OPERATOR_TOKEN_FILE is gone: log in with a user name and password.

### Features

- **web**: manage users and groups from the web
- **web**: log in as a named user and act with that user's credential
- **web**: describe the user and group audit events
- **web**: describe the login and user audit events
- **web**: say in the secret forms what a final newline does
- **web**: size the terminal font with A-, A+ and a reset
- **mcp**: list the tools of a server and edit the rules as json
- **web**: show the first model as the default start model
- **web**: draw the terminal with xterm 6 and WebGL
- **web**: take the subscription token from a mounted secret
- **web**: show the agents of an image and the start models
- **api**: keep the agents of an image and a start model per agent
- **web**: warn about plain http mcp servers
- **web**: pick a subscription for an anthropic provider
- **mcp**: reach MCP servers on the runner's host over plain http
- **model**: run Claude Code on a subscription
- **harness**: add Codex and Kimi Code
- **harness**: choose the agent of a run
- **web**: set the mount path of a secret
- **runner**: mount granted secrets in the VM from memory

### Bug Fixes

- **web**: sign the terminal hint with naos-api sign
- **web**: reload a page left open across an upgrade
- **mcp**: show the tool suggestions and send pasted keys
- **web**: keep run cards from overlapping in a short panel
- **web**: show a changed secret mount in the audit
- **model**: refuse what makes the provider act for the guest
- **web**: answer every loopback address

## naos-web-0.3.0 (2026-11-29)

### Features

- **api**: sign operator requests with short-lived credentials

### Bug Fixes

- **merge**: back up a host FIFO, bound the content viewer and its ranges
- **web**: answer a form error for nested MCP arguments and read only a decimal rule
- **web**: render the ten API audit events the web registry lacked
- **web**: spell out control, bidi and zero-width characters in guest paths
- **web**: refuse to be shown in a frame
- **web**: Ignore unknown sides in the content socket
- **web**: bound browser input and refuse malformed forms
- **web**: check ids before they reach api paths and download names
- **web**: show api error ids instead of paths and library text
- **web**: make the merge selection linear in the diff
- **web**: refuse foreign hosts and cross-origin writes
- **web**: version the static urls by their content

### Refactor

- **web**: take djLint's indentation in the MCP templates

### Build

- **ci**: pin the release's database, cache and BuildKit frontend by digest
- **npm**: copy the updated packages into static/vendor
- **npm**: Bump the npm group in /packages/web/vendor with 2 updates
- **github-actions**: add dependabot and the pins workflow

## naos-web-0.2.0 (2026-10-15)

### Features

- **web**: show entry content in the changes tab
- **web**: show the mcp gate in the gates tab
- **web**: show the model gate in the gates tab
- **web**: show policy names instead of ids
- **web**: name policies and delete finished runs
- **web**: offer gemini and current models in the policy form
- **web**: delete a policy and pick credentials from secrets
- **web**: delete an image and mark required fields
- **web**: show the shell gate in the gates tab
- **web**: manage mcp servers and the mcp policy of a run
- **web**: show the network gate in the gates tab
- **web**: show policy changes in the audit
- **web**: show the secrets granted to the agent
- **web**: edit and show the mcp rules
- **web**: read mcp servers from the registry
- **web**: add the model policy screens
- **web**: add the secrets screens
- **web**: merge a run from its Changes tab
- **web**: read the collected diff of a run on its Changes tab
- **web**: list policies and open each in a popup with its document, usage and a form
- **web**: list the audit trail and open each event in a popup with its logs
- **web**: list profiles and open each in a tabbed popup with a form and delete
- **web**: list images and open each in a tabbed popup with a register dialog
- **web**: list runners and open each in a tabbed popup
- **web**: show a run's audit timeline in its logs tab
- **web**: type into a run from its terminal
- **web**: ask in a popup before a stop or a rerun
- **web**: watch a run from its terminal tab
- **web**: inspect, stop and rerun a run from its overlay
- **web**: start a run from the new run dialog
- **web**: open a runner from the runs page
- **web**: the runs list over the api

### Bug Fixes

- **web**: require a name when saving an mcp policy
- **web**: redraw run statuses live
- **web**: require a model policy in the new run dialog
- **web**: keep device attribute answers out of the guest
- **web**: fill the model policy form and mark an auto image
- **web**: count the secrets of a run from its own entries
- **web**: show model gateway events in the logs and the audit trail
- **web**: keep model policies off the policy pages until their screens exist
- **web**: stretch the policy used-by cards and give their tables the board's columns
- **web**: draw the audit as the board does and link run, runner and policy
- **web**: keep the image digest in one piece around its line break
- **console**: hand the keyboard to the terminal the operator acted on
- **web**: follow the terminal by its scroll, as the boards have it
- **web**: close an overlay back to its page
- **web**: put the terminal toolbar the way the board has it
- **web**: center the page column
- **web**: drop the size note no board shows
- **web**: fit the terminal to the popup and the window
- **web**: scroll the new run dialog instead of shrinking it
- **web**: keep the shell when the nav is boosted
- **dev/stack**: serve the web ui on 8000 and build the stack every run

### Refactor

- **common**: drop the empty package

### Build

- **web**: carry model denials in the stub summary

## naos-web-0.1.0 (2026-09-20)

### Features

- **web**: add the htmx shell and shared components

### Build

- **cz**: version every package from its own config
- **ci**: release every package from its own tag
- **repo**: bootstrap tooling and component layout

### Documentation

- **packages**: give api and web a page of their own
