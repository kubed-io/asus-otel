"""The router seam (REPO-14, REPO-15, REPO-17): the scrubber, the recorder and the fake router."""

from __future__ import annotations

import functools
import importlib
import ipaddress
import json
import pkgutil
import re
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any

import aiohttp
import asusrouter
import pytest
from asusrouter import AsusData
from asusrouter.error import AsusRouterAccessError, AsusRouterConnectionError
from asusrouter.modules.client import AsusClient, AsusClientDescription
from asusrouter.modules.connection import ConnectionState
from asusrouter.modules.firmware import Firmware
from asusrouter.modules.identity import AsusDevice
from asusrouter.modules.ports import PortType

from kubed.asus_otel.config import load_settings
from kubed.asus_otel.groups import GROUPS, categories_for
from scripts.fixtures import FixtureError, Scrubber, from_json, record, to_json
from tests.fake_router import FakeAsusRouter, Step, fixtures, identity

FIXTURES = Path(__file__).parent / "fixtures"

# The hygiene check is independent of the scrubber and deliberately broader: it shares
# none of its patterns, word lists or helpers, so a blind spot there is not one here.
DOCUMENTATION_NETWORKS = [
    ipaddress.ip_network(n)
    for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32")
]
# RFC 2606 and RFC 6761 reserved names.
RESERVED = ("example.com", "example.net", "example.org", "example", "test", "invalid")
QUAD = re.compile(r"\d+\.\d+\.\d+\.\d+")
HEX12 = re.compile(r"[0-9A-Fa-f]{12}")
MAC_FORMS = re.compile(
    r"[0-9A-Fa-f]{2}(?:[:-][0-9A-Fa-f]{2}){5}|[0-9A-Fa-f]{4}(?:\.[0-9A-Fa-f]{4}){2}"
)
COLON_RUN = re.compile(r"[0-9A-Fa-f:.]*:[0-9A-Fa-f:.]*:[0-9A-Fa-f:.]*")
DOMAIN = re.compile(r"(?:[\w-]+\.)+[a-z]{2,}", re.IGNORECASE)
# A time with a UTC offset other than zero: the offset says where the router is.
LOCAL_TIME = re.compile(r"\d{2}:\d{2}:\d{2}(?:\.\d+)?([+-]\d{2}:\d{2})")
AT = re.compile(r"([^\s@/:]*)@([^\s@/:]*)")
URL_HOST = re.compile(r"://(?:[^/@\s]*@)?([^/:\s]*)")
SECRET_WORDS = {
    *("auth", "city", "cookie", "country", "email", "key", "location", "login"),
    *("pass", "passwd", "password", "psk", "pwd", "secret", "specific", "token"),
    *("url", "user", "username"),
}
NAME_WORDS = {"device", "host", "hostname", "hostnames", "isp", "name", "names"}
NAME_WORDS |= {"nickname", "node", "peer", "serial", "ssid"}
NAME_MAPS = {"hostnames", "names"}  # a dict under these keys is keyed by names
DEVICE = re.compile(r"device-\d+")


@functools.cache
def _library_enums() -> frozenset[str]:
    """Every `Class.MEMBER` AsusRouter defines, read from the library itself."""
    names = set()
    for info in pkgutil.walk_packages(asusrouter.__path__, "asusrouter."):
        if info.name.endswith("__main__"):
            continue
        module = importlib.import_module(info.name)
        for obj in vars(module).values():
            if isinstance(obj, type) and issubclass(obj, Enum) and obj is not Enum:
                names |= {f"{obj.__name__}.{member}" for member in obj.__members__}
    return frozenset(names)


def _key_words(key: str) -> set[str]:
    spaced = "".join(f"_{c}" if c.isupper() else c for c in key)
    # a trailing number is its own word: `key1` is key, 1
    spaced = re.sub(r"(?<=[a-z])(?=\d)", "_", spaced)
    return {w for w in re.split(r"[\W_]+", spaced.lower()) if w}


def _neutral(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Unspecified addresses and netmasks identify nothing (REPO-15)."""
    if address.is_unspecified:
        return True
    if address.version == 4:
        inverted = ~int(address) & 0xFFFFFFFF
        return (inverted & (inverted + 1)) == 0
    return False


def _documentation(text: str) -> bool:
    address = ipaddress.ip_interface(text).ip
    return _neutral(address) or any(address in n for n in DOCUMENTATION_NETWORKS)


def _reserved_name(host: str) -> bool:
    host = host.lower().rstrip(".")
    return host == "localhost" or any(
        host == r or host.endswith(f".{r}") for r in RESERVED
    )


def _harmless_host(host: str) -> bool:
    try:
        return _documentation(host)
    except ValueError:
        return _reserved_name(host) or bool(DEVICE.fullmatch(host))


def _text_hits(text: str) -> list[str]:
    hits = []
    for m in QUAD.finditer(text):
        # allowed: part of a longer dotted version, e.g. firmware 3.0.0.4.388_24198
        if re.match(r"\.\d", text[m.end() :]) or re.search(r"\d\.$", text[: m.start()]):
            continue
        octets = [int(o) for o in m[0].split(".")]
        if max(octets) > 255 or not _documentation(".".join(map(str, octets))):
            hits.append(m[0])
    # a MAC in any form, and any 12-hex run, must be the documentation 02:00:00 form:
    # the locally administered bit alone also marks a phone's real, randomised MAC
    for m in [*MAC_FORMS.finditer(text), *HEX12.finditer(text)]:
        if not re.sub(r"[^0-9A-Fa-f]", "", m[0]).startswith("020000"):
            hits.append(m[0])
    for run in COLON_RUN.findall(text):
        # the longest address in the run, from its leftmost possible start
        spans = (
            (start, end)
            for start in [0] + [i + 1 for i, c in enumerate(run) if c == ":"]
            for end in range(len(run), start, -1)
        )
        for start, end in spans:
            try:
                address = ipaddress.IPv6Address(run[start:end])
            except ValueError:
                continue
            if not _documentation(str(address)):
                hits.append(run)
            break
    if text not in _library_enums():  # `PortType.WAN` is a stored enum, not a host
        hits += [d for d in DOMAIN.findall(text) if not _reserved_name(d)]
    hits += [
        m[0] for m in LOCAL_TIME.finditer(text) if m[1] not in ("+00:00", "-00:00")
    ]
    hits += [
        m[0]
        for m in AT.finditer(text)
        if m[1] != "redacted" or not _harmless_host(m[2])
    ]
    hits += [h for h in URL_HOST.findall(text) if not _harmless_host(h)]
    return hits


def _harmless_name(text: str) -> bool:
    """A name a fixture may hold: already a documentation value, or not a name."""
    if text in ("", "redacted") or re.fullmatch(r"int:-?\d+", text):
        return True
    if text in _library_enums() or _harmless_host(text) or MAC_FORMS.fullmatch(text):
        return True
    try:
        ipaddress.ip_interface(text)
    except ValueError:
        return False
    return True


def real_values(tree: Any) -> list[str]:
    """What in a JSON tree is not a documentation value (REPO-15)."""
    found: list[str] = []

    def walk(value: Any, key: str, secret: bool) -> None:
        if secret and not (
            value is None or isinstance(value, bool) or value in ("", "redacted")
        ):
            found.append(f"{key}: {value!r}")
            return
        if isinstance(value, dict):
            names = bool(_key_words(key) & NAME_MAPS)
            for k, v in value.items():
                found.extend(_text_hits(k))
                # the keys of a dict of names, or a key repeating its value's name
                named = isinstance(v, dict) and any(
                    fv == k and _key_words(str(fk)) & NAME_WORDS for fk, fv in v.items()
                )
                if (names or named) and not _harmless_name(k):
                    found.append(f"{key} key: {k!r}")
                walk(v, k, bool(_key_words(k) & SECRET_WORDS))
        elif isinstance(value, list):
            for v in value:
                # OpenVPN's server user list holds `user>password` entries
                if (
                    "clients" in _key_words(key)
                    and isinstance(v, str)
                    and v != "redacted"
                ):
                    found.append(f"{key}: {v!r}")
                walk(v, key, secret)
        elif isinstance(value, str):
            found.extend(_text_hits(value))
            if key == "id" and value not in ("", "redacted"):
                found.append(f"id: {value!r}")
            if _key_words(key) & NAME_WORDS and not _harmless_name(value):
                found.append(f"{key}: {value!r}")

    walk(tree, "", False)
    return found


def _committed() -> dict[str, Any]:
    return {p.name: json.loads(p.read_text()) for p in sorted(FIXTURES.glob("*.json"))}


# --- the scrubber ------------------------------------------------------------------


def test_scrub_replaces_addresses_and_macs():
    raw = {
        "lan": {"ip": "192.168.1.5", "gateway": "10.0.0.1", "v6": "fe80::1"},
        "mac": "A4:5E:60:11:22:33",
        "clients": [{"name": "Living room TV"}],
    }
    scrubbed = Scrubber().scrub(raw)
    assert real_values(scrubbed) == []
    assert scrubbed["mac"].startswith("02:")
    assert scrubbed["clients"] == [{"name": "device-1"}]
    for text in scrubbed["lan"].values():
        assert _documentation(text), text
    assert "Living room TV" not in json.dumps(scrubbed)


def test_scrub_is_consistent():
    scrubber = Scrubber()
    out = scrubber.scrub({"a": "192.168.1.5", "b": ["192.168.1.5", "10.0.0.1"]})
    assert out["a"] == out["b"][0] != out["b"][1]
    # across calls too: one recording run scrubs every category with one Scrubber
    assert scrubber.scrub("192.168.1.5") == out["a"]
    mac = scrubber.scrub({"A4:5E:60:11:22:33": {"mac": "a4-5e-60-11-22-33"}})
    ((key, inner),) = mac.items()
    assert key.lower() == inner["mac"].replace("-", ":").lower()


def test_scrub_redacts_secrets_and_finds_embedded_addresses():
    raw = {
        "private_key": "c2VjcmV0",
        "password": "hunter2",
        "psk": True,
        "clients": ["user1>pass1"],
        "allowed_ips": ["10.6.0.2/32", "fd00::2/128"],
        "address": "nas.home.arpa",
        "note": "lease 10.0.0.9 for AA:BB:CC:00:11:22",
        "mask": "255.255.255.0",
        "firmware": "3.0.0.4.388_24198",
    }
    out = Scrubber().scrub(raw)
    assert out["private_key"] == out["password"] == "redacted"
    assert out["psk"] is True
    assert out["clients"] == ["redacted"]
    assert real_values(out) == []
    assert out["address"].split(".")[-2:] == ["example", "com"]
    assert out["mask"] == "255.255.255.0"
    assert out["firmware"] == "3.0.0.4.388_24198"


# Each probe is a leak a review found: the scrubbed output must hold none of its raw
# strings, and the independent hygiene check must find nothing in it.
PROBES = {
    "vpn client login": (
        {"login": "alice", "password": "hunter2"},
        ["alice", "hunter2"],
    ),
    "user words": (
        {"username": "alice", "user": "bob", "pass": "pw-one", "pwd": "pw-two"},
        ["alice", "bob", "pw-one", "pw-two"],
    ),
    "email key": ({"email": "alice@mail.lan"}, ["alice", "mail.lan"]),
    "secret under nesting": (
        {"password": {"value": "hunter2"}, "token": 99887766, "secret": ["s3cr3t"]},
        ["hunter2", "99887766", "s3cr3t"],
    ),
    "location": (
        {"location": "Springfield", "country": "Freedonia", "city": "Shelbyville"},
        ["springfield", "freedonia", "shelbyville"],
    ),
    "openvpn ccd": (
        {"specific_clients": "<1>laptop-alice>10.8.0.5>255.255.255.0"},
        ["laptop-alice", "10.8.0.5"],
    ),
    "ookla result id": (
        {"result": {"id": "123e4567-e89b-12d3-a456-426614174000", "persisted": True}},
        ["123e4567"],
    ),
    "numbered keys": (
        {
            "key1": "wep-one",
            "key4": "wep-four",
            "wpa_psk": "psk-one",
            "radius_key": "rk",
        },
        ["wep-one", "wep-four", "psk-one"],
    ),
    "url": ({"note": "see https://nas.lan:8443/x"}, ["nas.lan"]),
    "url userinfo, one label": (
        {"note": "https://alice:pw9@nas/admin"},
        ["alice", "pw9", "//nas/"],
    ),
    "email in text": ({"note": "mail alice@mail.lan"}, ["alice", "mail.lan"]),
    "host:port": ({"note": "nas.lan:8080"}, ["nas.lan"]),
    "trailing dot": ({"note": "gateway 10.0.0.1."}, ["10.0.0.1"]),
    "ipv6 after word:": ({"note": "dns:fe80::1"}, ["fe80"]),
    "leading zeros": ({"note": "010.000.000.001"}, ["010.000"]),
    "not an address": ({"note": "300.1.1.1"}, ["300.1.1.1"]),
    "bare mac": ({"mac": "A45E60112233", "A45E60112234": 1}, ["a45e6011223"]),
    "dotted mac": ({"mac": "a45e.6011.2233"}, ["a45e"]),
    "mac after letters": ({"note": "macA4:5E:60:11:22:33"}, ["a4:5e"]),
    "one-label hosts": (
        {"device": "nas", "hostname": "printer", "host": "gw"},
        ['"nas"', "printer", '"gw"'],
    ),
    "dict of names": (
        {"hostnames": {"laptop-alice": "10.0.0.5"}},
        ["laptop-alice", "10.0.0.5"],
    ),
    "fields under a name-like key": (
        {"my-device": {"ip": "10.0.0.5", "name": "laptop-alice"}},
        ["10.0.0.5", "laptop-alice"],
    ),
    "local utc offset": (
        {"datetime": {"$type": "datetime", "value": "2026-12-16T10:09:45-07:00"}},
        ["-07:00"],
    ),
    "dict keyed by its name": (
        {"x": {"laptop-alice": {"name": "laptop-alice"}}},
        ["laptop-alice"],
    ),
}


@pytest.mark.parametrize("probe", PROBES)
def test_scrub_leaves_no_probe_behind(probe: str):
    raw, leaks = PROBES[probe]
    out = Scrubber().scrub(raw)
    text = json.dumps(out).lower()
    assert [leak for leak in leaks if leak in text] == [], text
    assert real_values(out) == [], text
    assert real_values(raw) != [], "the hygiene check must see the raw leak too"


def test_scrub_keeps_the_instant_of_a_datetime_in_utc():
    out = Scrubber().scrub({"$type": "datetime", "value": "2026-12-16T10:09:45-07:00"})
    assert out == {"$type": "datetime", "value": "2026-12-16T17:09:45+00:00"}


def test_scrub_keeps_integer_and_enum_keys_under_a_dict_of_names():
    raw = {"names": {"int:1": "laptop-alice", "PortType.WAN": "x", "laptop-bob": 1}}
    keys = list(Scrubber().scrub(raw)["names"])
    assert keys[:2] == ["int:1", "PortType.WAN"]
    assert keys[2] != "laptop-bob"
    # a key that is itself a name does not turn its value's field names into names
    fields = Scrubber().scrub({"my-device": {"ip": "10.0.0.5", "name": "x"}})
    assert list(next(iter(fields.values()))) == ["ip", "name"]


def test_scrub_raises_when_the_documentation_pool_runs_out():
    scrubber = Scrubber()
    with pytest.raises(FixtureError, match="pool exhausted"):
        for n in range(3 * 254 + 1):
            scrubber.scrub(f"10.0.{n // 256}.{n % 256}")


# --- the committed fixtures --------------------------------------------------------


def test_committed_fixtures_hold_no_real_values():
    committed = _committed()
    expected = {f"{c.value}.json" for cats in GROUPS.values() for c in cats} | {
        "identity.json"
    }
    assert set(committed) == expected
    for name, tree in committed.items():
        assert real_values(tree) == [], name


def test_committed_fixtures_are_already_scrubbed():
    """A fresh scrubber changes nothing: every value is in the form the scrubber writes."""
    for name, tree in _committed().items():
        assert Scrubber().scrub(tree) == tree, name


def test_fixtures_load_as_the_library_types():
    loaded = fixtures()
    assert set(loaded) == set(categories_for(GROUPS))
    assert isinstance(loaded[AsusData.FIRMWARE]["current"], Firmware)
    assert isinstance(loaded[AsusData.BOOTTIME]["datetime"], datetime)
    assert all(isinstance(c, AsusClient) for c in loaded[AsusData.CLIENTS].values())
    assert set(loaded[AsusData.PORTS]) <= set(PortType)
    assert 0 in loaded[AsusData.WAN]  # integer keys come back as integers
    assert isinstance(identity(), AsusDevice)
    for name, tree in _committed().items():
        assert to_json(from_json(tree)) == tree, name


def test_the_stored_form_refuses_what_would_not_read_back():
    """A value the fake could not rebuild fails to record; the message never quotes it."""
    for value in (object(), {"int:42": 1}, "PortType.WAN", {True: 1}):
        with pytest.raises(FixtureError) as caught:
            to_json(value)
        assert "42" not in str(caught.value) and "WAN" not in str(caught.value)


def test_the_stored_form_keeps_integer_and_digit_string_keys_apart():
    """A real reading holds both: `1` and `"1"` must each read back as themselves."""
    value = {1: "a", "1": "b", "ports": {0: {"00": None, "0": []}}}
    stored = to_json(value)
    assert from_json(json.loads(json.dumps(stored))) == value
    assert to_json(from_json(stored)) == stored


# --- the fake router (REPO-17) -----------------------------------------------------


def test_fake_refuses_anything_but_the_four_reads():
    fake = FakeAsusRouter(fixtures())
    with pytest.raises(AssertionError, match="COL-2"):
        fake.async_set_state  # noqa: B018
    with pytest.raises(AssertionError, match="COL-2"):
        fake._connection  # noqa: B018  (COL-13: no private attribute of the library)


def test_fake_takes_asusrouter_keywords_only():
    fake = FakeAsusRouter(fixtures(), hostname="router.example.com", use_ssl=True)
    assert fake.init_kwargs == {"hostname": "router.example.com", "use_ssl": True}
    with pytest.raises(TypeError):
        FakeAsusRouter(fixtures(), hostnme="router.example.com")
    with pytest.raises(AssertionError, match="dumpback"):
        FakeAsusRouter(fixtures(), dumpback=lambda *a: None)


async def test_fake_answers_reads_and_reports_requests():
    """Ruling: ok -> on_request(200); error -> on_request(None) then raise; cached -> no request."""
    seen: list[int | None] = []
    data = fixtures()
    fake = FakeAsusRouter(
        data,
        script=[
            Step("async_get_data", AsusData.WAN),
            Step("async_get_data", AsusData.WAN, "cached"),
            Step("async_get_data", AsusData.CPU, "error"),
            Step("async_get_data", AsusData.RAM, "empty"),
            Step("async_connect", outcome="error", error=AsusRouterAccessError()),
        ],
    )
    fake.on_request = seen.append

    with pytest.raises(AsusRouterAccessError):
        await fake.async_connect()
    assert await fake.async_connect() is True
    assert await fake.async_get_identity() == identity()

    first = await fake.async_get_data(AsusData.WAN, force=True)
    assert first == data[AsusData.WAN]
    assert seen == [200]

    first["mutated"] = True
    cached = await fake.async_get_data(AsusData.WAN, force=True)
    assert cached is first  # the previous value, no request
    assert seen == [200]

    with pytest.raises(AsusRouterConnectionError):
        await fake.async_get_data(AsusData.CPU, force=True)
    assert seen == [200, None]

    assert await fake.async_get_data(AsusData.RAM, force=True) == {}
    assert seen == [200, None, 200]

    again = await fake.async_get_data(AsusData.WAN, force=True)
    assert "mutated" not in again  # a fresh read is a fresh copy of the fixture
    await fake.async_disconnect()

    assert fake.calls == [
        ("async_connect",),
        ("async_connect",),
        ("async_get_identity", False),
        ("async_get_data", AsusData.WAN, True),
        ("async_get_data", AsusData.WAN, True),
        ("async_get_data", AsusData.CPU, True),
        ("async_get_data", AsusData.RAM, True),
        ("async_get_data", AsusData.WAN, True),
        ("async_disconnect",),
    ]
    assert fake.script == []


# --- the recorder ------------------------------------------------------------------


async def test_recorder_writes_only_scrubbed_json(tmp_path: Path):
    raw = fixtures()
    raw[AsusData.CLIENTS] = {
        "A4:5E:60:11:22:33": AsusClient(
            state=ConnectionState.CONNECTED,
            description=AsusClientDescription(
                name="Living room TV", mac="A4:5E:60:11:22:33", vendor="Example"
            ),
        )
    }
    raw[AsusData.WAN]["internet"]["ip_address"] = "100.64.12.34"
    device = AsusDevice(
        serial="R1A2B3C4D5", mac="A4:5E:60:00:00:01", model="RT-EXAMPLE"
    )
    made: list[FakeAsusRouter] = []

    def factory(**kwargs: Any) -> FakeAsusRouter:
        made.append(
            FakeAsusRouter(
                raw,
                device=device,
                script=[Step("async_get_data", AsusData.VPNC, "error")],
                **kwargs,
            )
        )
        return made[-1]

    settings = load_settings(
        {
            "ASUS_OTEL_HOST": "router.example.com",
            "ASUS_OTEL_USERNAME": "admin",
            "ASUS_OTEL_PASSWORD": "not-a-real-password",
        }
    )
    await record(tmp_path, settings, router_factory=factory)

    (fake,) = made
    assert "dumpback" not in fake.init_kwargs
    assert isinstance(fake.init_kwargs["session"], aiohttp.ClientSession)
    assert fake.init_kwargs["session"].closed
    config = {k.value: v for k, v in fake.init_kwargs["connection_config"].items()}
    assert config == {"verify_ssl": True, "strict_ssl": True, "allow_fallback": False}
    wanted = categories_for(GROUPS)
    assert [c for c in fake.calls if c[0] == "async_get_data"] == [
        ("async_get_data", c, True) for c in wanted
    ]
    assert fake.calls[-1] == ("async_disconnect",)

    written = {p.name for p in tmp_path.iterdir()}
    assert written == {f"{c.value}.json" for c in wanted if c != AsusData.VPNC} | {
        "identity.json"
    }
    for path in tmp_path.iterdir():
        text = path.read_text()
        assert "Living room TV" not in text and "R1A2B3C4D5" not in text, path.name
        assert "not-a-real-password" not in text, path.name
        assert real_values(json.loads(text)) == [], path.name
    clients = from_json(json.loads((tmp_path / "clients.json").read_text()))
    ((mac, client),) = clients.items()
    assert mac.startswith("02:") and client.description.mac == mac
    assert re.fullmatch(r"device-\d+", client.description.name)
