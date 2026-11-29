from functools import cache
from typing import Annotated

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

TokenHash = Annotated[str | None, Field(pattern=r"^[0-9a-f]{64}$")]
MasterKey = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Kid = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,32}$")]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="NAOS_", hide_input_in_errors=True)

    database_url: str
    database_auto_migrate: bool = False
    allowed_mount_roots: list[str] = []
    operator_token_sha256: TokenHash = None
    runner_enrollment_token_sha256: TokenHash = None
    # Keys that sign operator credentials, by id; the one named by master_kid issues new ones.
    master_keys: dict[Kid, MasterKey] = {}
    master_kid: Kid | None = None
    # Keys that encrypt the stored secrets, by id; the one named by secret_kid encrypts new ones.
    secret_keys: dict[Kid, MasterKey] = {}
    secret_kid: Kid | None = None
    cache_url: str | None = None
    lease_ttl_seconds: Annotated[int, Field(ge=5, le=3600)] = 60
    runner_token_ttl_seconds: Annotated[int, Field(ge=60, le=604800)] = 86400
    run_credential_ttl_seconds: Annotated[int, Field(ge=60, le=3600)] = 300
    console_limit_bytes: Annotated[int, Field(ge=4096, le=1 << 30)] = 8 << 20
    lease_sweep_interval_seconds: Annotated[int, Field(ge=1, le=3600)] = 15


@cache
def get_settings() -> Settings:
    return Settings()
