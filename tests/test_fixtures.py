"""The router seam (REPO-14, REPO-15, REPO-17): the scrubber, the recorder and the fake router."""

from __future__ import annotations

import ipaddress
import json
import re
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import aiohttp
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

DOCUMENTATION_NETWORKS = [
    ipaddress.ip_network(n)
    for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32")
]
IPV4 = re.compile(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?![\d.])")
MAC = re.compile(
    r"(?<![0-9A-Fa-f:-])[0-9A-Fa-f]{2}(?:[:-][0-9A-Fa-f]{2}){5}(?![0-9A-Fa-f:-])"
)
SECRET_KEYS = {"token", "password", "passwd", "psk", "secret", "key", "auth"}


def _strings(value: Any, key: str = "") -> Iterator[tuple[str, str]]:
    """Every (key, string) in a JSON tree, dict keys included."""
    if isinstance(value, dict):
        for k, v in value.items():
            yield "", k
            yield from _strings(v, k)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v, key)
    elif isinstance(value, str):
        yield key, value


def _tokens(key: str) -> set[str]:
    """`private_key` and `privateKey` both name a key."""
    return set(
        re.split(r"[^a-z0-9]+", re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key).lower())
    )


def _neutral(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Unspecified addresses and netmasks identify nothing."""
    if address.is_unspecified:
        return True
    if address.version == 4:
        bits = int(address)
        inverted = ~bits & 0xFFFFFFFF
        return (inverted & (inverted + 1)) == 0
    return False


def _documentation(text: str) -> bool:
    address = ipaddress.ip_interface(text).ip
    return _neutral(address) or any(address in n for n in DOCUMENTATION_NETWORKS)


def real_values(tree: Any) -> list[str]:
    """What in a JSON tree is not a documentation value (REPO-15)."""
    found = []
    for key, text in _strings(tree):
        try:
            if not _documentation(text):
                found.append(text)
        except ValueError:
            pass
        found += [ip for ip in IPV4.findall(text) if not _documentation(ip)]
        found += [m for m in MAC.findall(text) if not int(m[:2], 16) & 0x02]
        if _tokens(key) & SECRET_KEYS and text not in ("", "redacted"):
            found.append(f"{key}={text}")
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
    assert out["address"].endswith(".example.com")
    assert out["mask"] == "255.255.255.0"
    assert out["firmware"] == "3.0.0.4.388_24198"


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
    for value in (object(), {"42": 1}, "PortType.WAN", {True: 1}):
        with pytest.raises(FixtureError) as caught:
            to_json(value)
        assert "42" not in str(caught.value) and "WAN" not in str(caught.value)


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
