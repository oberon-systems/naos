## runner-0.3.0 (2026-12-09)

### Features

- **runner**: wire the console to hvc0 when the image states it
- **mcp**: list the tools of a server and edit the rules as json
- **runner**: wake the runner when its runs change
- **runner**: start the agent on the first model it speaks
- **runner**: mount the subscription token without an mcp grant
- **runner**: start each agent on the start model of its policy
- **mcp**: reach MCP servers on the runner's host over plain http
- **model**: run Claude Code on a subscription
- **runner**: keep a provider url that ends in its version
- **harness**: let Gemini CLI reach its models
- **runner**: serve Google's own API in the model gateway
- **harness**: add Codex and Kimi Code
- **runner**: let the model gateway pass what Codex sends
- **harness**: choose the agent of a run
- **runner**: mount granted secrets in the VM from memory

### Bug Fixes

- **mcp**: show the tool suggestions and send pasted keys
- **runner**: drop unlisted images on every pass
- **runner**: keep the cached images across restarts
- **runner**: hash an image only when it is downloaded
- **runner**: ship the console without waiting for a tick
- **runner**: keep the rust-vmm crates on the versions fuse-backend-rs uses
- **runner**: let a restarted agent use the MCP gate again
- **model**: refuse what makes the provider act for the guest

### Build

- **cargo**: Bump virtio-queue from 0.17.0 to 0.18.0
- **cargo**: Bump vhost-user-backend from 0.21.0 to 0.24.1
- **cargo**: Bump vhost from 0.15.0 to 0.18.1
- **cargo**: Bump vm-memory from 0.17.1 to 0.18.0
- **smoke**: test a locally built agents image

## runner-0.2.1 (2026-11-29)

### Bug Fixes

- **merge**: back up a host FIFO, bound the content viewer and its ranges
- **runner**: hold the runner to its own capacity, spec ceilings and answer sizes
- **runner**: close the small leaks and bounds of the runner gateways
- **runner**: keep image downloads public and stop a VM whose model port is taken
- **runner**: bound every read of the upper disk during collection
- **runner**: match an MCP prefix only up to a name boundary and never across a percent escape
- **runner**: refuse a console attach the audit spool cannot record
- **runner**: pin the shell gate's git to a checked repository with no filter driver
- **runner**: stop a VM whose console or boot log passes its cap
- **runner**: cap the model gateway's guest connections and their read time
- **runner**: hold the model budget against parallel and abandoned calls
- **audit**: refuse an invalid runner event alone instead of its whole batch
- **runner**: fence the VMs within one heartbeat of a lost lease
- **runner**: mark every executable and agent instruction file sensitive
- **runner**: refuse home mounts reached through a symlink
- **runner**: bound the values the runner takes from the api
- **runner**: refuse a console attach that cannot be audited
- **runner**: make an existing private dir private
- **runner**: never merge group or world writable files
- **runner**: reserve output tokens before a model request
- **runner**: refuse dot segments after an mcp prefix
- **runner**: charge mcp listings to the call budget
- **runner**: drop kept mcp grants when a policy update is refused
- **runner**: refuse ipv6 ranges that carry ipv4 addresses
- **runner**: answer the guest gate failures with codes and ids
- **runner**: send error codes and ids instead of error text
- **runner**: fence as soon as the lease is lost mid-pass
- **runner**: bound the work on the agent's diff
- **runner**: mark more host-run files and new exec bits sensitive
- **runner**: refuse symlink targets that climb back through a name
- **runner**: refuse a base image naming an external data file
- **runner**: take only short string and integer mcp request ids
- **runner**: pin only the address an ip allow rule names
- **runner**: stop the git gate at its mount
- **runner**: pin the network gate's DNS for every spelling of the host
- **runner**: count rejected heartbeats without fetch_update

### Build

- **cargo**: Bump nix from 0.31.3 to 0.32.0
- **cargo**: Bump nix from 0.30.1 to 0.31.3
- **cargo**: Bump sha2 from 0.10.9 to 0.11.1
- **runner**: move to tokio-tungstenite 0.30

### Documentation

- **docs**: move the roadmap out of the docs
- **docs**: say that installing again updates
- **docs**: show upgrading and uninstalling in the readmes

## runner-0.2.0 (2026-10-15)

### Features

- **release**: install the runner of a release
- **runner**: read entry content for the api
- **runner**: serve the openai responses api
- **runner**: serve a gemini provider in the openai format
- **runner**: start goose and hand it the model
- **runner**: boot only the image the api handed over
- **runner**: apply a changed model policy to a running vm
- **runner**: apply a changed network policy to a running vm
- **runner**: apply a changed shell policy to a running vm
- **runner**: swap the mcp policy of a running vm
- **runner**: serve granted secrets from the broker
- **runner**: enforce the mcp rules in the broker
- **runner**: serve each Run a model gateway on its naos.model port
- **runner**: report where the agent runs
- **runner**: hold a console socket to the api and type into the guest
- **runner**: apply the console size inside the guest
- **runner**: ship the console log to the api

### Bug Fixes

- **runner**: let go of what a run holds when it ends
- **runner**: start a claimed run from a fresh read
- **runner**: serve the model gateway over vsock instead of a serial port
- **runner**: prepare the state directory at start

### Build

- **dev/stack**: kickstart the whole stack locally

### Documentation

- **docs**: describe installing a release

## runner-0.1.0 (2026-09-20)

### Features

- **runner**: install the runner from the github releases
- **runner**: spool audit events and post them to the api
- **runner**: merge the decided diff and archive the agent's changes
- **runner**: collect the workspace diff from the upper disk
- **runner**: share the run workspace read-only through virtiofsd
- **mcp**: proxy external mcp servers through the broker
- **mcp**: serve the run gates as mcp tools
- **mcp**: serve the guest mcp port with no tools
- **shell**: add the per-Run shell gate
- **network**: add the per-Run network gate
- **images**: register image urls, agent downloads them itself
- **runner**: add qemu runtime, image cache and console
- **runner**: add runner registration, leases and reconciliation
- **packages**: add api and runner skeletons with fail-closed stubs

### Bug Fixes

- **network**: pin every resolved address, not just the last
- **runtime**: verify that runs stay apart
- **shell**: cap git output while reading and test every limit
- **shell**: run filesystem walks off the async threads
- **mcp**: hand credentials to the first start and sync running vms
- **runner**: renew the lease while reconcile runs

### Refactor

- **runner**: rename the crate and binary to naos-runner
- **runner**: call the runs endpoints of the api
- **runner**: use tasks endpoints
- **runner**: move modules into sleipnir libs layout

### Build

- **cz**: version every package from its own config
- **repo**: bootstrap tooling and component layout
