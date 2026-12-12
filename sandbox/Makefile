# The sandbox image for naos: built on the packer base image, released on a sandbox-<version> tag.

TOOLS := $(abspath ../.packer)
BUILD := $(abspath ../build)

export PATH := $(TOOLS)/bin:$(PATH)
export PACKER_PLUGIN_PATH := $(TOOLS)/plugins

.DEFAULT_GOAL := build
.PHONY: install validate build

install:
	$(MAKE) -C ../packer install

validate: export PKR_VAR_base_sha256 := 0000000000000000000000000000000000000000000000000000000000000000
validate:
	packer init . && packer fmt -check . && packer validate -var build_password=validate-only .

# The base is built again: packer logs in to it with the password of this build.
build:
	export PKR_VAR_build_password="$$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"; \
	(cd ../packer/base && packer init . && packer build -force .) && \
	export PKR_VAR_base_sha256="$$(cut -d' ' -f1 $(BUILD)/base/SHA256SUMS)" && \
	packer init . && packer build -force .
