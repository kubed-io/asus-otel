"""Settings (CFG): everything the process reads from the environment."""

import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    NoDecode,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from kubed.asus_otel.groups import ALL_GROUPS, DEFAULT_GROUPS

PREFIX = "ASUS_OTEL_"


class ConfigError(Exception):
    """A setting is missing or invalid; names variables, never values."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix=PREFIX, extra="ignore")

    host: str
    username: str
    password: SecretStr | None = None
    password_file: Path | None = None
    use_ssl: bool = True
    port: int | None = Field(default=None, ge=1, le=65535)
    verify_ssl: bool = True
    ca_file: Path | None = None
    name: str | None = None

    interval: int = Field(default=30, ge=10)
    timeout: int = Field(default=10, ge=1)
    categories: Annotated[frozenset[str], NoDecode] = DEFAULT_GROUPS
    client_events: bool = False
    client_hold: int = Field(default=120, ge=0)

    export_interval: int | None = Field(default=None, ge=1)
    health_port: int = Field(default=8000, ge=1, le=65535)
    log_level: str = "INFO"

    profiles: SecretStr | None = None
    profile_cpu: bool = True
    profile_memory: bool = True
    profile_sample_rate: int = Field(default=20, ge=1, le=1000)

    @field_validator("categories", mode="before")
    @classmethod
    def _split_categories(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value
        names = frozenset(p.strip() for p in value.split(",") if p.strip())
        unknown = sorted(names - ALL_GROUPS)
        if unknown:
            raise ValueError(f"unknown group {', '.join(unknown)}")
        return names

    @field_validator("log_level", mode="before")
    @classmethod
    def _level_name(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value
        name = value.strip().upper()
        if name not in logging.getLevelNamesMapping():
            raise ValueError("not a logging level name")
        return name

    @model_validator(mode="after")
    def _check(self) -> "Settings":
        if (self.password is None) == (self.password_file is None):
            raise ValueError(
                "exactly one of ASUS_OTEL_PASSWORD, ASUS_OTEL_PASSWORD_FILE is required"
            )
        if self.password_file is not None:
            try:
                # as written: universal newlines would turn a lone "\r" into "\n"
                with self.password_file.open(newline="") as file:
                    text = file.read()
            except OSError as exc:
                raise ValueError(
                    f"ASUS_OTEL_PASSWORD_FILE cannot be read ({type(exc).__name__})"
                ) from None
            # one line ending only; any other whitespace belongs to the password
            for ending in ("\r\n", "\n"):
                if text.endswith(ending):
                    text = text.removesuffix(ending)
                    break
            self.password = SecretStr(text)
        if self.timeout >= self.interval:
            raise ValueError("ASUS_OTEL_TIMEOUT must be less than ASUS_OTEL_INTERVAL")
        if self.export_interval is None:
            self.export_interval = self.interval
        return self

    @property
    def router_name(self) -> str:
        return self.name or self.host

    def password_value(self) -> str:
        assert self.password is not None  # _check guarantees it
        return self.password.get_secret_value()


class _Isolated(Settings):
    """Settings from an explicit mapping only; the process environment is not read."""

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        **_sources: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (init_settings,)


def _describe(error: dict[str, Any]) -> str:
    loc = error["loc"]
    if loc:
        var = f"{PREFIX}{str(loc[0]).upper()}"
        # only our own validators' messages are passed on; pydantic's can quote input
        if error["type"] == "value_error":
            return f"{var}: {str(error['msg']).removeprefix('Value error, ')}"
        return f"{var}: {error['type']}"
    return str(error["msg"]).removeprefix("Value error, ")


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    """Load the settings from `environ` (default: the process environment)."""
    try:
        if environ is None:
            return Settings()  # type: ignore[call-arg]
        values = {
            k[len(PREFIX) :].lower(): v
            for k, v in environ.items()
            if k.startswith(PREFIX)
        }
        return _Isolated(**values)  # type: ignore[arg-type]
    except ValidationError as exc:
        raise ConfigError(
            "; ".join(_describe(dict(e)) for e in exc.errors(include_input=False))
        ) from None
