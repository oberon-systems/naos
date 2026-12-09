## image-0.7.0 (2026-12-09)

### Features

- **image**: log naos in on the virtio console hvc0

### Build

- **image**: pin minimatch 11.0.10 under the agent clis
- **image**: Bump @anthropic-ai/claude-code

### Documentation

- **docs**: describe users, groups and the first login

## image-0.6.1 (2026-12-06)

### Bug Fixes

- **image**: draw the console in colour
- **image**: skip the onboarding of Claude Code

## image-0.6.0 (2026-12-04)

### Features

- **runner**: start each agent on the start model of its policy
- **api**: keep the agents of an image and a start model per agent
- **model**: run Claude Code on a subscription
- **image**: add Flightdeck to Claude Code
- **harness**: let Gemini CLI reach its models
- **harness**: add Codex and Kimi Code
- **image**: share the MCP gate port between agents
- **harness**: choose the agent of a run
- **runner**: mount granted secrets in the VM from memory

### Bug Fixes

- **image**: point goose's anthropic provider at the model gateway

### Build

- **image**: Bump @moonshot-ai/kimi-code
- **image**: Bump the agents group across 1 directory with 5 updates
- **image**: Bump minimatch and @earendil-works/pi-coding-agent

## image-0.5.2 (2026-11-29)

### Bug Fixes

- **packer**: build the agents image on the host CPU

## image-0.5.1 (2026-11-29)

### Bug Fixes

- **release**: isolate the stack's database and cache and pin what the installers build
- **scripts**: count guest devices and tell the runner's vsock listener by pid

### Build

- **image**: Bump @anthropic-ai/claude-code
- **packer**: QEMU plugin 1.1.8
- **image**: Bump the agents group
- **image**: Alpine 3.24.4
- **image**: Bump the agents group across 1 directory with 2 updates
- **packer**: install the agent clis without npm install scripts
- **packer**: check the base image's sha256 in the agents build
- **image**: Bump the agents group across 1 directory with 2 updates
- **image**: pin the agent CLIs by lockfile and check goose by sha256

## image-0.5.0 (2026-10-12)

### Features

- **image**: install goose as the default agent

### Bug Fixes

- **image**: grow the root filesystem to the image disk

## image-0.4.1 (2026-09-30)

### Bug Fixes

- **image**: reach the model gateway over vsock

## image-0.4.0 (2026-09-30)

### Features

- **image**: pipe the model gateway to the runner and point agents at it
- **image**: follow the console size the runner sends

## image-0.3.1 (2026-09-17)

### Bug Fixes

- **packer**: keep the upper disk in the format the runner reads

## image-0.3.0 (2026-09-17)

### Features

- **packer**: mount the run workspace as a read-only share with an overlay

## image-0.2.1 (2026-09-17)

### Bug Fixes

- **packer**: fail the probe on any virtio device but disk and serial

## image-0.2.0 (2026-09-16)

### Features

- **packer**: base, agent: added native embeded mcp into image

## image-0.1.1 (2026-09-13)

## image-0.1.0 (2026-09-13)

### Features

- **images**: register image urls, agent downloads them itself

### Build

- **packer**: write the image changelog on bump
- **tests**: move test targets to make/tests
- **packer**: build base and agents together in the packer image
- **packer**: add alpine agent images and release workflow
- **repo**: bootstrap tooling and component layout

### Documentation

- **docs**: describe images, qemu runtime, console and packer
