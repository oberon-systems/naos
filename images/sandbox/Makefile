# The sandbox image is built by ../Makefile, together with its base.

.DEFAULT_GOAL := build
.PHONY: install validate build

install validate:
	$(MAKE) -C .. $@

build:
	$(MAKE) -C .. sandbox
