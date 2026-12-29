smoke:
	ROOT=$(ROOT) VENV=$(VENV) TEMP_DIR=$(TEMP_DIR) MAKE=$(MAKE) bash smoke.sh

# NAOS_SMOKE_SANDBOX names a sandbox image to test instead of the one make -C images sandbox left.
smoke-sandbox:
	@version="$$(sed -n 's/^  version: //p' $(ROOT)/images/sandbox/.cz.yaml)"; \
	image="$${NAOS_SMOKE_SANDBOX:-$(ROOT)/build/sandbox/naos-sandbox-$$version.qcow2}"; \
	$(VENV)/bin/python sandbox_smoke.py "$$image" && \
	NAOS_TEST_SANDBOX="$$image" cargo test -p naos-runner -- --ignored real_sandbox
