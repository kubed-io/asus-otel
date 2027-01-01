"""Settings (CFG): everything the process reads from the environment."""

from pathlib import Path
from typing import Annotated, Any

from kubed.config import NoDecode
from kubed.core import Config, Field, Label, Logging, Property, config
from kubed.core.logs.key import Level
from kubed.http.auth.section import AuthSettings
from kubed.http.serving.section import HttpSettings
from pydantic import SecretStr, ValidationInfo, field_validator, model_validator

from kubed.asus_otel.groups import ALL_GROUPS, DEFAULT_GROUPS


# its name is the prefix: `interval` is ASUS_OTEL_INTERVAL
@config("asus_otel")
class Settings(Config):
    host: str = Field("", validate_default=True)
    username: str = Field("", validate_default=True)
    # as it is written, and never a reference such as file://
    password: SecretStr | None = Field(None, references=False)
    password_file: Path | None = None
    use_ssl: bool = True
    port: int | None = Field(None, ge=1, le=65535)
    verify_ssl: bool = True
    ca_file: Path | None = None
    name: str | None = None

    interval: int = Field(30, ge=10)
    timeout: int = Field(10, ge=1)
    categories: Annotated[frozenset[str], NoDecode] = DEFAULT_GROUPS
    client_events: bool = False
    client_hold: int = Field(120, ge=0)

    export_interval: int | None = Field(None, ge=1)

    profiles: SecretStr | None = Field(None, references=False)
    profile_cpu: bool = True
    profile_memory: bool = True
    profile_sample_rate: int = Field(20, ge=1, le=1000)

    @field_validator("host", "username")
    @classmethod
    def _is_given(cls, value: str, info: ValidationInfo) -> str:
        # the error of a required field that is missing names no variable
        if not value:
            raise ValueError(f"ASUS_OTEL_{str(info.field_name).upper()} is required")
        return value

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


# what a function that needs the settings asks for
SETTINGS = Annotated[Property[Settings], Label("asus_otel")]


@config("server")
class HealthServer(HttpSettings):
    """RUN-4: what answers the probes."""

    # every address: the kubelet probes the pod's own
    host: str = Field("0.0.0.0", env="ASUS_OTEL_HEALTH_HOST", arg="--host")
    port: int = Field(8000, ge=1, le=65535, env="ASUS_OTEL_HEALTH_PORT", arg="--port")
    graceful_timeout: float = Field(
        0.5, ge=0, env="GRACEFUL_TIMEOUT", arg="--graceful-timeout"
    )
    openapi: bool = Field(False, env="OPENAPI", arg="--openapi")


@config("auth")
class Auth(AuthSettings):
    """Off, as it is meant: nothing but the two probes is served."""

    enabled: bool | None = Field(False, env="AUTH_ENABLED", arg="--auth-enabled")


@config("logging")
class Logs(Logging):
    """RUN-5, CFG-10."""

    level: Level = Field("INFO", env="ASUS_OTEL_LOG_LEVEL", arg="--log-level")

    @field_validator("level", mode="before")
    @classmethod
    def _other_names(cls, value: Any) -> Any:
        # Python's other names for a level, which kubed-core doesn't know
        names = {"WARN": "WARNING", "FATAL": "CRITICAL", "NOTSET": "DEBUG"}
        return names.get(str(value).strip().upper(), value)
