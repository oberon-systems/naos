# Local images for the compose stack; a deployment pulls the published ones.
# The tags come from the same .env compose reads, so what is built is what runs.

# Only the two image names are read: .env holds secrets, which make syntax would mangle.
env = $(shell sed -n 's/^$(1)=//p' .env 2>/dev/null | tail -n 1)
NAOS_API_IMAGE ?= $(or $(call env,NAOS_API_IMAGE),ghcr.io/oberon-systems/naos-api:latest)
NAOS_WEB_IMAGE ?= $(or $(call env,NAOS_WEB_IMAGE),ghcr.io/oberon-systems/naos-web:latest)

.PHONY: images image-api image-web migrate up down


# images
images: image-api image-web

image-api:
	docker build -f ../images/api/Dockerfile -t $(NAOS_API_IMAGE) ..

image-web:
	docker build -f ../images/web/Dockerfile -t $(NAOS_WEB_IMAGE) ..


# stack
migrate:
	docker compose run --rm api naos-api migrate

up:
	docker compose up -d

down:
	docker compose down
