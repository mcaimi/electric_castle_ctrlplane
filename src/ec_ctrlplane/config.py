"""Control plane settings: listen address, web UI location, managed backends and gateways."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import ClassVar

from pydantic import BaseModel, Field, HttpUrl, SecretStr, field_validator, model_validator

DEFAULT_CONFIG_PATH = Path("config.toml")
CONFIG_ENV_VAR = "EC_CTRLPLANE_CONFIG"


class ConfigError(ValueError):
    """Raised when the configuration file is missing or invalid."""


class ServerSettings(BaseModel):
    host: str = "127.0.0.1"
    port: int = Field(default=8900, ge=1, le=65535)
    # Built web UI (the `dist/` output of electric_castle_ui). Unset: only the API is served.
    ui_dir: Path | None = None


class UpstreamSettings(BaseModel):
    """Common fields of an upstream reached with a server-side API key."""

    kind: ClassVar[str] = "upstream"

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    name: str
    url: HttpUrl
    api_key: SecretStr | None = None
    api_key_env: str | None = None
    api_key_file: Path | None = None
    timeout_s: float = Field(default=10.0, gt=0)

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("name must not be blank")
        return value

    @property
    def base_url(self) -> str:
        return str(self.url).rstrip("/")

    def resolve_api_key(self) -> str:
        """Return the key from the env var, then the file, then the inline value."""
        if self.api_key_env:
            value = os.environ.get(self.api_key_env, "").strip()
            if value:
                return value
        if self.api_key_file:
            try:
                value = self.api_key_file.expanduser().read_text().strip()
            except OSError as exc:
                raise ConfigError(
                    f"{self.kind} {self.id!r}: cannot read api_key_file: {exc}"
                ) from exc
            if value:
                return value
        if self.api_key is not None and self.api_key.get_secret_value().strip():
            return self.api_key.get_secret_value().strip()
        raise ConfigError(
            f"{self.kind} {self.id!r}: no API key (set api_key_env, api_key_file or api_key)"
        )


class BackendSettings(UpstreamSettings):
    """An electric_castle manager."""

    kind: ClassVar[str] = "backend"

    # Timeout for proxied calls that block until the backend finishes slow work (runtime and GPU
    # rescans). Above the backend's own 120s cap on `vllm --version`.
    slow_timeout_s: float = Field(default=150.0, gt=0)

    @model_validator(mode="after")
    def _slow_timeout_not_shorter(self) -> BackendSettings:
        if self.slow_timeout_s < self.timeout_s:
            raise ValueError("slow_timeout_s must not be shorter than timeout_s")
        return self


class GatewaySettings(UpstreamSettings):
    """An electric_castle AI gateway, managed through its admin API with the admin key."""

    kind: ClassVar[str] = "gateway"

    # Address inference clients use to reach the gateway (its root, without `/v1`). Shown in the
    # UI; `url` is how the control plane reaches the admin API and is never exposed.
    public_url: HttpUrl | None = None

    @property
    def public_base_url(self) -> str | None:
        return str(self.public_url).rstrip("/") if self.public_url else None


class Settings(BaseModel):
    server: ServerSettings = Field(default_factory=ServerSettings)
    backends: list[BackendSettings] = Field(default_factory=list)
    gateways: list[GatewaySettings] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_ids(self) -> Settings:
        upstreams: list[list[BackendSettings] | list[GatewaySettings]] = [
            self.backends,
            self.gateways,
        ]
        for items in upstreams:
            seen: set[str] = set()
            for item in items:
                if item.id in seen:
                    raise ValueError(f"duplicate {item.kind} id {item.id!r}")
                seen.add(item.id)
        return self


def load_settings(path: Path | None = None) -> Settings:
    """Load settings from TOML. The path defaults to $EC_CTRLPLANE_CONFIG, then ./config.toml."""
    if path is None:
        env_path = os.environ.get(CONFIG_ENV_VAR)
        path = Path(env_path) if env_path else DEFAULT_CONFIG_PATH
    try:
        raw = tomllib.loads(path.expanduser().read_text())
    except FileNotFoundError as exc:
        raise ConfigError(f"config file not found: {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {path}: {exc}") from exc
    try:
        return Settings.model_validate(raw)
    except ValueError as exc:
        raise ConfigError(f"invalid config in {path}: {exc}") from exc
