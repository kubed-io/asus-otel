"""Record scrubbed router fixtures, and the JSON form they are stored in (REPO-15).

    python scripts/fixtures.py record <dir>

reads the ``ASUS_OTEL_*`` settings, reads the router's identity and every category
the metric groups name once with ``force=True``, and writes ``<dir>/<category>.json``
and ``<dir>/identity.json``. A reading is scrubbed in memory before it is written:
nothing raw touches the disk, and the library is never given a ``dumpback``. Read
every file by hand before committing it.

The stored form (``to_json`` / ``from_json``) keeps AsusRouter's types: an enum member
is the string ``"Class.MEMBER"``, in values and dict keys alike; an integer dict key
is its decimal string; a ``datetime``, a ``Firmware`` and the library's dataclasses
are objects tagged ``"$type"``.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import ipaddress
import json
import re
import ssl
import sys
from collections.abc import Callable, Sequence
from datetime import datetime
from enum import Enum
from itertools import count
from pathlib import Path
from typing import Any

import aiohttp
from asusrouter import AsusRouter
from asusrouter.connection_config import ARConnectionConfigKey
from asusrouter.modules.client import (
    AsusClient,
    AsusClientConnection,
    AsusClientConnectionWlan,
    AsusClientDescription,
)
from asusrouter.modules.connection import (
    ConnectionState,
    ConnectionStatus,
    ConnectionType,
    InternetMode,
)
from asusrouter.modules.endpoint import (
    Endpoint,
    EndpointControl,
    EndpointNoCheck,
    EndpointService,
    EndpointTools,
)
from asusrouter.modules.endpoint.error import AccessError
from asusrouter.modules.endpoint.wan import AsusDualWAN
from asusrouter.modules.firmware import (
    Firmware,
    FirmwareType,
    WebsError,
    WebsFlag,
    WebsUpdate,
    WebsUpgrade,
)
from asusrouter.modules.identity import AsusDevice
from asusrouter.modules.ip_address import IPAddressType
from asusrouter.modules.openvpn import AsusOVPNClient, AsusOVPNServer
from asusrouter.modules.ports import PortCapability, PortSpeed, PortType, USBSpeed
from asusrouter.modules.vpnc import AsusVPNC, AsusVPNType
from asusrouter.modules.wireguard import AsusWireGuardClient, AsusWireGuardServer
from asusrouter.modules.wlan import Wlan

from kubed.asus_otel.config import ConfigError, Settings, load_settings
from kubed.asus_otel.groups import ALL_GROUPS, categories_for

# --- the stored form ---------------------------------------------------------------

# Every enum the recorded categories and the identity hold. A reading with any other
# enum fails to record rather than writing a value the fake cannot read back.
ENUMS: dict[str, type[Enum]] = {
    cls.__name__: cls
    for cls in (
        AccessError,
        AsusDualWAN,
        AsusOVPNClient,
        AsusOVPNServer,
        AsusVPNC,
        AsusVPNType,
        AsusWireGuardClient,
        AsusWireGuardServer,
        ConnectionState,
        ConnectionStatus,
        ConnectionType,
        Endpoint,
        EndpointControl,
        EndpointNoCheck,
        EndpointService,
        EndpointTools,
        FirmwareType,
        InternetMode,
        IPAddressType,
        PortCapability,
        PortSpeed,
        PortType,
        USBSpeed,
        WebsError,
        WebsFlag,
        WebsUpdate,
        WebsUpgrade,
        Wlan,
    )
}
DATACLASSES: dict[str, type] = {
    cls.__name__: cls
    for cls in (
        AsusClient,
        AsusClientConnection,
        AsusClientConnectionWlan,
        AsusClientDescription,
        AsusDevice,
    )
}
TAG = "$type"


class FixtureError(ValueError):
    """A value with no faithful stored form. Its message never quotes the value."""


_ENUM_NAME = re.compile(r"(\w+)\.(\w+)")
_INT_KEY = re.compile(r"-?\d+")


def _as_enum(text: str) -> Enum | None:
    match = _ENUM_NAME.fullmatch(text)
    if match and match[1] in ENUMS:
        return ENUMS[match[1]].__members__.get(match[2])
    return None


def _string(text: str) -> str:
    if _as_enum(text) is not None:
        raise FixtureError("a string would read back as an enum")
    return text


def _key(key: Any) -> str:
    if isinstance(key, Enum):
        return f"{type(key).__name__}.{key.name}"
    if isinstance(key, bool):
        raise FixtureError("no stored form for a bool key")
    if isinstance(key, int):
        return str(key)
    if isinstance(key, str):
        if _INT_KEY.fullmatch(key):
            raise FixtureError("a string key would read back as an integer")
        return _string(key)
    raise FixtureError(f"no stored form for a {type(key).__name__} key")


def to_json(value: Any) -> Any:
    """A library value as JSON (tuples become lists; everything else round-trips)."""
    if isinstance(value, Enum):
        if ENUMS.get(type(value).__name__) is not type(value):
            raise FixtureError(f"unknown enum {type(value).__name__}")
        return f"{type(value).__name__}.{value.name}"
    if isinstance(value, datetime):
        return {TAG: "datetime", "value": value.isoformat()}
    if isinstance(value, Firmware):
        return {TAG: "Firmware", "value": str(value)}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        name = type(value).__name__
        if DATACLASSES.get(name) is not type(value):
            raise FixtureError(f"unknown dataclass {name}")
        fields = {
            f.name: to_json(getattr(value, f.name)) for f in dataclasses.fields(value)
        }
        return {TAG: name, **fields}
    if isinstance(value, dict):
        return {_key(k): to_json(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [to_json(v) for v in value]
    if isinstance(value, str):
        return _string(value)
    if value is None or isinstance(value, bool | int | float):
        return value
    raise FixtureError(f"no stored form for {type(value).__name__}")


def _from_key(key: str) -> Any:
    if _INT_KEY.fullmatch(key):
        return int(key)
    member = _as_enum(key)
    return key if member is None else member


def from_json(value: Any) -> Any:
    """The library value a stored JSON value stands for."""
    if isinstance(value, dict):
        tag = value.get(TAG)
        if tag == "datetime":
            return datetime.fromisoformat(value["value"])
        if tag == "Firmware":
            return Firmware(value["value"])
        if tag is not None:
            fields = {k: from_json(v) for k, v in value.items() if k != TAG}
            return DATACLASSES[tag](**fields)
        return {_from_key(k): from_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [from_json(v) for v in value]
    if isinstance(value, str):
        member = _as_enum(value)
        return value if member is None else member
    return value


# --- the scrubber ------------------------------------------------------------------

DOCUMENTATION_V4 = tuple(
    ipaddress.IPv4Network(n)
    for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")
)
DOCUMENTATION_V6 = ipaddress.IPv6Network("2001:db8::/32")
EXAMPLE_DOMAINS = ("example.com", "example.net", "example.org")

# Keys split into words (`private_key`, `privateKey`: private, key), matched by word.
SECRET_WORDS = frozenset(
    {"auth", "cookie", "key", "passwd", "password", "psk", "secret", "token", "url"}
)
NAME_WORDS = frozenset(
    {"host", "hostname", "isp", "name", "nickname", "serial", "ssid"}
)
# OpenVPN's `clients` is the server's user list, `user>password` each.
SECRET_LISTS = frozenset({"clients"})

_MAC = re.compile(
    r"(?<![0-9A-Fa-f:-])[0-9A-Fa-f]{2}([:-])(?:[0-9A-Fa-f]{2}\1){4}[0-9A-Fa-f]{2}"
    r"(?![0-9A-Fa-f:-])"
)
_IPV6 = re.compile(
    r"(?<![\w:.])(?=[0-9A-Fa-f.]*:[0-9A-Fa-f.]*:)[0-9A-Fa-f:.]+(?![\w:.])"
)
_IPV4 = re.compile(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?![\d.])")
_HOSTNAME = re.compile(r"(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}", re.ASCII)
_DEVICE = re.compile(r"device-\d+")


def _words(key: str) -> set[str]:
    return set(
        re.split(r"[^a-z0-9]+", re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key).lower())
    )


def _neutral(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """An unspecified address or a netmask: kept, as they identify nothing."""
    if address.is_unspecified:
        return True
    if isinstance(address, ipaddress.IPv4Address):
        inverted = ~int(address) & 0xFFFFFFFF
        return inverted & (inverted + 1) == 0
    return False


class Scrubber:
    """Replaces what identifies a router, its network or its people.

    One instance maps the same input to the same output for as long as it lives, so one
    recording run scrubs every category with one Scrubber. Values already in
    documentation form are kept: the documentation address ranges, MACs starting
    ``02:00:00``, ``device-<n>``, ``redacted`` and names under ``example.com``.

    - IPv4 -> 192.0.2.0/24, then 198.51.100.0/24, then 203.0.113.0/24; IPv6 ->
      2001:db8::/32. Unspecified addresses and netmasks are kept. Addresses are found
      inside longer strings too.
    - MAC -> ``02:00:00:xx:xx:xx`` (locally administered), keeping separator and case.
    - A string under a key named like a name, host, SSID or serial -> ``device-<n>``;
      a DNS name anywhere -> ``device-<n>.example.com``.
    - A string under a key naming a token, password, key, secret or auth ->
      ``redacted``, as is every string in a ``clients`` list. Booleans and numbers
      under those keys are kept.
    """

    def __init__(self) -> None:
        self._v4 = (a for net in DOCUMENTATION_V4 for a in net.hosts())
        self._v6 = count(1)
        self._macs = count(1)
        self._names = count(1)
        self._seen: dict[tuple[str, str], str] = {}

    def scrub(self, value: Any, key: str = "") -> Any:
        if isinstance(value, dict):
            return {
                (self._text(k) if isinstance(k, str) else k): self.scrub(v, str(k))
                for k, v in value.items()
            }
        if isinstance(value, list):
            secret = key in SECRET_LISTS
            return [
                self._redact(v) if secret and isinstance(v, str) else self.scrub(v, key)
                for v in value
            ]
        if not isinstance(value, str):
            return value
        words = _words(key)
        if words & SECRET_WORDS:
            return self._redact(value)
        if words & NAME_WORDS:
            return self._name(value)
        return self._text(value)

    @staticmethod
    def _redact(value: str) -> str:
        return "redacted" if value else value

    def _once(self, kind: str, raw: str, make: Callable[[], str]) -> str:
        if (kind, raw) not in self._seen:
            self._seen[kind, raw] = make()
        return self._seen[kind, raw]

    def _name(self, value: str) -> str:
        if not value or value == "redacted" or _DEVICE.fullmatch(value):
            return value
        if value.lower().endswith(EXAMPLE_DOMAINS):
            return value
        return self._once("name", value, lambda: f"device-{next(self._names)}")

    def _text(self, text: str) -> str:
        if _as_enum(text) is not None:  # `PortType.WAN` reads as a DNS name
            return text
        text = _MAC.sub(self._mac, text)
        text = _IPV6.sub(self._ip, text)
        text = _IPV4.sub(self._ip, text)
        if _HOSTNAME.fullmatch(text) and not text.lower().endswith(EXAMPLE_DOMAINS):
            text = f"{self._name(text.lower())}.example.com"
        return text

    def _mac(self, match: re.Match[str]) -> str:
        raw = match[0]
        sep = match[1]
        canonical = raw.replace(sep, ":").lower()
        if canonical.startswith("02:00:00:"):
            return raw

        def make() -> str:
            n = next(self._macs)
            digits = f"{n:06x}"
            return f"02:00:00:{digits[0:2]}:{digits[2:4]}:{digits[4:6]}"

        out = self._once("mac", canonical, make).replace(":", sep)
        return out.upper() if raw.isupper() else out

    def _ip(self, match: re.Match[str]) -> str:
        try:
            address = ipaddress.ip_address(match[0])
        except ValueError:
            return match[0]
        if _neutral(address):
            return match[0]
        if isinstance(address, ipaddress.IPv4Address):
            if any(address in net for net in DOCUMENTATION_V4):
                return match[0]
            return self._once("ip", str(address), lambda: str(next(self._v4)))
        if address in DOCUMENTATION_V6:
            return match[0]
        return self._once(
            "ip", str(address), lambda: str(DOCUMENTATION_V6[next(self._v6)])
        )


# --- the recorder ------------------------------------------------------------------


def _ssl_for(settings: Settings) -> ssl.SSLContext | bool:
    # The collector's own TLS rule (COL-14), until it lands there to import.
    if not settings.verify_ssl:
        return False
    if settings.ca_file is not None:
        context = ssl.create_default_context(cafile=settings.ca_file)
        context.verify_flags &= ~ssl.VERIFY_X509_STRICT
        return context
    return True


def _write(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n")


async def record(
    directory: Path,
    settings: Settings,
    *,
    router_factory: Callable[..., Any] = AsusRouter,
) -> None:
    """Read the identity and every category once; write each scrubbed, never raw."""
    directory.mkdir(parents=True, exist_ok=True)
    scrubber = Scrubber()
    connector = aiohttp.TCPConnector(ssl=_ssl_for(settings))
    async with aiohttp.ClientSession(connector=connector) as session:
        router = router_factory(
            hostname=settings.host,
            username=settings.username,
            password=settings.password_value(),
            port=settings.port,
            use_ssl=settings.use_ssl,
            session=session,
            connection_config={
                ARConnectionConfigKey.VERIFY_SSL: settings.verify_ssl,
                ARConnectionConfigKey.STRICT_SSL: True,
                ARConnectionConfigKey.ALLOW_FALLBACK: False,
            },
        )
        await router.async_connect()
        try:
            device = await router.async_get_identity()
            _write(directory / "identity.json", scrubber.scrub(to_json(device)))
            for category in categories_for(ALL_GROUPS):
                try:
                    reading = await router.async_get_data(category, force=True)
                except Exception as exc:  # noqa: BLE001 - a failed read skips only its category
                    # the type only: an exception's text can carry what the router sent
                    print(f"{category.value}: {type(exc).__name__}", file=sys.stderr)
                    continue
                # a FixtureError stops the run: the codec needs the new type first
                _write(
                    directory / f"{category.value}.json",
                    scrubber.scrub(to_json(reading)),
                )
        finally:
            await router.async_disconnect()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fixtures.py", description=__doc__.splitlines()[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)
    recorder = commands.add_parser(
        "record", help="record scrubbed fixtures into a directory"
    )
    recorder.add_argument("directory", type=Path)
    args = parser.parse_args(argv)
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 2
    try:
        asyncio.run(record(args.directory, settings))
    except FixtureError as exc:
        print(f"record failed: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - its text can carry what the router sent
        print(f"record failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
