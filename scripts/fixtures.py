"""Record scrubbed router fixtures, and the JSON form they are stored in (REPO-15).

    python scripts/fixtures.py record <dir>

reads the ``ASUS_OTEL_*`` settings, reads the router's identity and every category
the metric groups name once with ``force=True``, and writes ``<dir>/<category>.json``
and ``<dir>/identity.json``. A reading is scrubbed in memory before it is written:
nothing raw touches the disk, and the library is never given a ``dumpback``. Read
every file by hand before committing it.

The stored form (``to_json`` / ``from_json``) keeps AsusRouter's types: an enum member
is the string ``"Class.MEMBER"``, in values and dict keys alike; an integer dict key
is ``"int:<n>"``, so a digit-string key stays a string; a ``datetime``, a
``Firmware`` and the library's dataclasses are objects tagged ``"$type"``.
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
from datetime import UTC, datetime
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
_INT_KEY = re.compile(r"int:(-?\d+)")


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
        return f"int:{key}"
    if isinstance(key, str):
        if key.startswith("int:"):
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
    if match := _INT_KEY.fullmatch(key):
        return int(match[1])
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
# Reserved names (RFC 2606, RFC 6761): kept as they are.
EXAMPLE_DOMAINS = ("example.com", "example.net", "example.org", "example", "test")
EXAMPLE_DOMAINS += ("invalid", "localhost")

# Keys split into words (`private_key`, `privateKey`: private, key), matched by word.
# Everything under a secret key is redacted, however deep, except booleans and nulls.
SECRET_WORDS = frozenset(
    {"auth", "cookie", "email", "key", "login", "pass", "passwd", "password", "psk"}
    | {"pwd", "secret", "token", "url", "user", "username"}
    # where the router, or a speedtest server near it, is
    | {"city", "country", "location"}
)
# OpenVPN's per-client config lines, `<1>name>address>mask` each.
SECRET_KEYS = frozenset({"specific_clients"})
# A string id (Ookla's result id); numeric ids (ports, servers) are kept.
SECRET_STRING_KEYS = frozenset({"id"})
# OpenVPN's `clients` is the server's user list, `user>password` each.
SECRET_LISTS = frozenset({"clients"})
NAME_WORDS = frozenset(
    {"device", "host", "hostname", "hostnames", "isp", "name", "names", "nickname"}
    | {"node", "peer", "serial", "ssid"}
)

# Keys whose dict maps names to values: its keys are names too.
NAME_MAPS = frozenset({"hostnames", "names"})

_HEX = "0-9A-Fa-f"
_MAC = re.compile(  # colon or dash separated, not inside a longer run
    rf"(?<![:-])[{_HEX}]{{2}}([:-])(?:[{_HEX}]{{2}}\1){{4}}[{_HEX}]{{2}}(?![{_HEX}:-])"
)
_MAC_DOTTED = re.compile(  # Cisco's a45e.6011.2233
    rf"(?<![{_HEX}.])[{_HEX}]{{4}}\.[{_HEX}]{{4}}\.[{_HEX}]{{4}}(?![{_HEX}.])"
)
_MAC_BARE = re.compile(rf"(?<![{_HEX}])[{_HEX}]{{12}}(?![{_HEX}])")
# A run of hex, colons and dots with two colons; which part is an address is parsed.
_IPV6 = re.compile(rf"(?<![{_HEX}:.])(?=[{_HEX}.]*:[{_HEX}.]*:)[{_HEX}:.]+")
# Not part of a longer dotted number (`3.0.0.4.388_24198` is a firmware version).
_IPV4 = re.compile(r"(?<!\d)(?<!\d\.)\d{1,3}(?:\.\d{1,3}){3}(?!\d)(?!\.\d)")
_URL = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)(?:([^/@\s]*)@)?([^/:\s?#\[\]]+)")
_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@([A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?)")
_HOSTNAME = re.compile(
    r"(?<![\w.-])(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+[A-Za-z]{2,}(?![\w-])",
    re.ASCII,
)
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


def _reserved(host: str) -> bool:
    host = host.lower().rstrip(".")
    return any(host == d or host.endswith(f".{d}") for d in EXAMPLE_DOMAINS)


def _is_address(text: str) -> bool:
    try:
        ipaddress.ip_interface(text)
    except ValueError:
        return any(p.fullmatch(text) for p in (_MAC, _MAC_DOTTED, _MAC_BARE)) or bool(
            _IPV4.fullmatch(text)
        )
    return True


class Scrubber:
    """Replaces what identifies a router, its network or its people.

    One instance maps the same input to the same output for as long as it lives, so one
    recording run scrubs every category with one Scrubber. Values already in
    documentation form are kept: the documentation address ranges, MACs starting
    ``02:00:00``, ``device-<n>``, ``redacted`` and the reserved example names.

    - IPv4 -> 192.0.2.0/24, then 198.51.100.0/24, then 203.0.113.0/24; IPv6 ->
      2001:db8::/32. Unspecified addresses and netmasks are kept. A dotted quad that
      is no address (an octet over 255) is redacted.
    - MAC (``a4:5e:…``, ``a4-5e-…``, ``a45e.6011.2233``, ``a45e60112233``) ->
      ``02:00:00:xx:xx:xx`` in the same form and case.
    - A DNS name -> ``device-<n>.example.com``; a URL's or an email's user ->
      ``redacted``; a single-label host in a URL or email -> ``device-<n>``.
    - A string under a key named like a name, host, device, node, SSID or serial ->
      ``device-<n>`` (an address there is scrubbed as an address), and so is the key
      of a dict mapping names: under ``names``/``hostnames``, or naming its own value.
    - Anything under a key naming a secret, a user or a location -> ``redacted``,
      except booleans and nulls; so is every string in a ``clients`` list.
    - A stored datetime keeps its instant, in UTC: a local offset says where it is.

    Every pattern is searched inside longer strings and in dict keys too.
    """

    def __init__(self) -> None:
        self._v4 = (a for net in DOCUMENTATION_V4 for a in net.hosts())
        self._v6 = count(1)
        self._macs = count(1)
        self._names = count(1)
        self._seen: dict[tuple[str, str], str] = {}

    def scrub(self, value: Any, key: str = "") -> Any:
        words = _words(key)
        if words & SECRET_WORDS or key in SECRET_KEYS:
            return self._redact(value)
        if isinstance(value, dict):
            if value.get(TAG) == "datetime":
                return self._datetime(value)
            names = bool(words & NAME_MAPS)
            return {
                self._key(k, v, names): self.scrub(v, str(k)) for k, v in value.items()
            }
        if isinstance(value, list):
            secret = key in SECRET_LISTS
            return [
                self._redact(v) if secret and isinstance(v, str) else self.scrub(v, key)
                for v in value
            ]
        if not isinstance(value, str):
            return value
        if key in SECRET_STRING_KEYS:
            return self._redact(value)
        if words & NAME_WORDS:
            return self._name(value)
        return self._text(value)

    @staticmethod
    def _redact(value: Any) -> Any:
        if value is None or isinstance(value, bool) or value in ("", "redacted"):
            return value
        return "redacted"

    @staticmethod
    def _datetime(value: dict[str, Any]) -> dict[str, Any]:
        """The same instant in UTC: a local offset says where the router is."""
        moment = datetime.fromisoformat(value["value"])
        if moment.tzinfo is not None:
            moment = moment.astimezone(UTC)
        return {**value, "value": moment.isoformat()}

    def _key(self, key: Any, value: Any, names: bool) -> Any:
        if not isinstance(key, str) or _INT_KEY.fullmatch(key) or _as_enum(key):
            return key
        if names or (
            isinstance(value, dict)
            and any(v == key and _words(str(k)) & NAME_WORDS for k, v in value.items())
        ):
            return self._name(key)
        return self._text(key)

    def _once(self, kind: str, raw: str, make: Callable[[], str]) -> str:
        if (kind, raw) not in self._seen:
            self._seen[kind, raw] = make()
        return self._seen[kind, raw]

    def _name(self, value: str) -> str:
        if not value or value == "redacted" or _DEVICE.fullmatch(value):
            return value
        if _reserved(value) or _as_enum(value) is not None:
            return value
        if _is_address(value):
            return self._text(value)
        return self._once("name", value, lambda: f"device-{next(self._names)}")

    def _host(self, host: str) -> str:
        """A host named in a URL or an email: an address, a DNS name or one label."""
        if _reserved(host) or _is_address(host) or _DEVICE.fullmatch(host):
            return host
        if "." in host:
            return f"{self._name(host.lower().rstrip('.'))}.example.com"
        return self._name(host.lower())

    def _text(self, text: str) -> str:
        if _as_enum(text) is not None:  # `PortType.WAN` reads as a DNS name
            return text
        for pattern in (_MAC, _MAC_DOTTED, _MAC_BARE):
            text = pattern.sub(self._mac, text)
        text = _IPV6.sub(self._ipv6, text)
        text = _IPV4.sub(self._ipv4, text)
        text = _URL.sub(self._url, text)
        text = _EMAIL.sub(lambda m: f"redacted@{self._host(m[1])}", text)
        return _HOSTNAME.sub(lambda m: self._host(m[0]), text)

    def _url(self, match: re.Match[str]) -> str:
        scheme, user, host = match.groups()
        return f"{scheme}{'' if user is None else 'redacted@'}{self._host(host)}"

    def _mac(self, match: re.Match[str]) -> str:
        raw = match[0]
        digits = re.sub(rf"[^{_HEX}]", "", raw).lower()
        if digits.startswith("020000"):
            return raw

        def make() -> str:
            return f"020000{next(self._macs):06x}"

        out = self._once("mac", digits, make)
        if "." in raw:
            out = ".".join(out[i : i + 4] for i in (0, 4, 8))
        elif len(raw) > 12:
            out = raw[2].join(out[i : i + 2] for i in range(0, 12, 2))
        return out.upper() if raw.isupper() else out

    def _address(self, address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str:
        """The documentation address standing in for `address`."""
        if isinstance(address, ipaddress.IPv4Address):

            def make() -> str:
                if (replacement := next(self._v4, None)) is None:
                    raise FixtureError("documentation IPv4 pool exhausted")
                return str(replacement)

            return self._once("ip", str(address), make)
        return self._once(
            "ip", str(address), lambda: str(DOCUMENTATION_V6[next(self._v6)])
        )

    @staticmethod
    def _kept(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
        if _neutral(address):
            return True
        if isinstance(address, ipaddress.IPv4Address):
            return any(address in net for net in DOCUMENTATION_V4)
        return address in DOCUMENTATION_V6

    def _ipv4(self, match: re.Match[str]) -> str:
        octets = [int(o) for o in match[0].split(".")]
        if max(octets) > 255:
            return "redacted"
        address = ipaddress.IPv4Address(".".join(map(str, octets)))
        return match[0] if self._kept(address) else self._address(address)

    def _ipv6(self, match: re.Match[str]) -> str:
        run = match[0]
        starts = [0] + [i + 1 for i, c in enumerate(run) if c == ":"]
        for start in starts:  # `dns:fe80::1` and `fe80::1.` hold an address too
            for end in dict.fromkeys((len(run), len(run.rstrip(".:")))):
                try:
                    address = ipaddress.IPv6Address(run[start:end])
                except ValueError:
                    continue
                if self._kept(address):
                    return run
                return f"{run[:start]}{self._address(address)}{run[end:]}"
        return run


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
