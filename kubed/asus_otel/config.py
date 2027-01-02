"""Settings (CFG): everything the process reads from the environment."""

import re
from dataclasses import dataclass
from pathlib import Path

from kubed.core import SecretStr, file, setting

from kubed.asus_otel.groups import ALL_GROUPS, DEFAULT_GROUPS


def groups(text: str) -> frozenset[str]:
    names = frozenset(part.strip() for part in text.split(",") if part.strip())
    if unknown := sorted(names - ALL_GROUPS):
        raise ValueError(f"unknown group {', '.join(unknown)}")
    return names


def level(text: str) -> str:
    # Python's other names for a level, which kubed-core doesn't know
    names = {"WARN": "WARNING", "FATAL": "CRITICAL", "NOTSET": "DEBUG"}
    name = text.strip().upper()
    return names.get(name, name)


# its name is the prefix: `interval` is ASUS_OTEL_INTERVAL
@setting("asus_otel")
@dataclass
class Settings:
    host: str = setting()
    username: str = setting()
    # as they are written, and never a reference such as file://
    password: SecretStr | None = setting(default=None, references=False)
    password_file: SecretStr | None = setting(default=None, read=file, references=False)
    use_ssl: bool = setting(default=True)
    port: int | None = setting(default=None, ge=1, le=65535)
    verify_ssl: bool = setting(default=True)
    ca_file: Path | None = setting(default=None)
    name: str | None = setting(default=None)

    interval: int = setting(default=30, ge=10)
    timeout: int = setting(default=10, ge=1)
    categories: frozenset[str] = setting(default=DEFAULT_GROUPS, read=groups)
    client_events: bool = setting(default=False)
    client_hold: int = setting(default=120, ge=0)

    export_interval: int | None = setting(default=None, ge=1)

    profiles: SecretStr | None = setting(default=None, references=False)
    profile_cpu: bool = setting(default=True)
    profile_memory: bool = setting(default=True)
    profile_sample_rate: int = setting(default=20, ge=1, le=1000)

    def __post_init__(self) -> None:
        if (self.password is None) == (self.password_file is None):
            raise ValueError("exactly one of password and password_file is required")
        if self.password_file is not None:
            text = self.password_file.get_secret_value()
            # one line ending only; any other whitespace belongs to the password
            self.password = SecretStr(re.sub(r"\r?\n\Z", "", text))
            self.password_file = None
        if self.timeout >= self.interval:
            raise ValueError("timeout must be less than interval")
        if self.export_interval is None:
            self.export_interval = self.interval

    @property
    def router_name(self) -> str:
        return self.name or self.host

    def password_value(self) -> str:
        assert self.password is not None  # __post_init__ guarantees it
        return self.password.get_secret_value()


# RUN-4: what answers the probes. Every address: the kubelet probes the pod's own
setting("server.host", default="0.0.0.0", env="ASUS_OTEL_HEALTH_HOST")
setting("server.port", ge=1, le=65535, env="ASUS_OTEL_HEALTH_PORT")
setting("server.graceful_timeout", default=0.5)
setting("server.openapi", default=False)
# off, as it is meant: nothing but the two probes is served
setting("auth.enabled", default=False)
# RUN-5, CFG-10
setting("logging.level", read=level, env="ASUS_OTEL_LOG_LEVEL")
