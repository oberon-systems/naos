# syntax=docker/dockerfile:1@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183
# Build from the repository root: docker build -f docker/api/Dockerfile .
FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b

WORKDIR /srv
# Only the hashed lock, the one the scans read, is installed; the package adds no dependency.
COPY docker/api/requirements.txt requirements.txt
COPY packages/api packages/api
# Every Debian security update the pinned base predates is taken; versions move with Debian.
RUN pip install --no-cache-dir --require-hashes -r requirements.txt \
    && pip install --no-cache-dir --no-deps --no-build-isolation ./packages/api \
    && rm -rf packages requirements.txt \
    && pip uninstall --yes pip \
    && apt-get update \
    && apt-get upgrade --yes --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

USER nobody
EXPOSE 8000
CMD ["uvicorn", "--factory", "naos_api.app:create_app", "--host", "0.0.0.0", "--port", "8000"]
