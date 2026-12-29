# The VM images of naos: `base` from the Alpine ISO, then `agents` or `sandbox` on top of it.

PACKER_VERSION := 1.16.0
# The zip's hash lives here, not in a SHA256SUMS fetched from the same host as the zip.
PACKER_SHA256 := 5edcd14ab59b535040c512dbecd6ec9ef976a000b073c19d93e4c431c948581e
# The container the release workflows build in; they read this line.
PACKER_IMAGE := hashicorp/packer:1.16.0@sha256:9253cde2b9fa493d87e49c06b93d53dc6bb238d423956a0fbdb967608981e7c1
TOOLS := $(abspath ../.packer)
BUILD := $(abspath ../build)

export PATH := $(TOOLS)/bin:$(PATH)
export PACKER_PLUGIN_PATH := $(TOOLS)/plugins

.DEFAULT_GOAL := build
.PHONY: install validate build agents sandbox run clean


# tools
install:
	@packer version 2> /dev/null | grep -qx "Packer v$(PACKER_VERSION)" && exit 0; \
	mkdir -p $(TOOLS)/bin && cd $(TOOLS)/bin && \
	curl -fsSLO https://releases.hashicorp.com/packer/$(PACKER_VERSION)/packer_$(PACKER_VERSION)_linux_amd64.zip && \
	echo "$(PACKER_SHA256)  packer_$(PACKER_VERSION)_linux_amd64.zip" | sha256sum -c - && \
	unzip -o -q packer_$(PACKER_VERSION)_linux_amd64.zip packer && rm packer_$(PACKER_VERSION)_*


# image
validate: export PKR_VAR_base_sha256 := 0000000000000000000000000000000000000000000000000000000000000000
validate:
	@for image in base agents sandbox; do \
		(cd $$image && packer init . && packer fmt -check . \
			&& packer validate -var build_password=validate-only .) || exit 1; \
	done

build: IMAGES := agents sandbox
agents sandbox: IMAGES = $@

# The password only lets packer log in while it builds, so every build makes its own base.
build agents sandbox:
	export PKR_VAR_build_password="$$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"; \
	(cd base && packer init . && packer build -force .) && \
	export PKR_VAR_base_sha256="$$(cut -d' ' -f1 $(BUILD)/base/SHA256SUMS)" && \
	for image in $(IMAGES); do \
		(cd $$image && packer init . && packer build -force .) || exit 1; \
	done

# Boots a throwaway agents VM the way the runner does: no network, console here, probes in a log.
# AGENT picks what naos-session starts.
run: AGENT ?= goose
run:
	qemu-system-x86_64 -enable-kvm -cpu host -m 2048 -smp 2 \
		-drive file=$(BUILD)/agents/naos-agents-$$(sed -n 's/^  version: //p' agents/.cz.yaml).qcow2,if=virtio,snapshot=on \
		-fw_cfg name=opt/naos/session,string='{"agent":"$(AGENT)"}' \
		-nic none -display none -serial null -serial file:$(BUILD)/agents-boot.log \
		-device virtio-serial-pci -chardev stdio,id=console,mux=on,signal=off \
		-device virtconsole,chardev=console -mon chardev=console

clean:
	rm -rf $(BUILD)
