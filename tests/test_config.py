"""Settings: CFG-1 to CFG-12, and the metric groups (MET-1)."""

from pathlib import Path

import pytest
from asusrouter import AsusData
from kubed.config import ConfigError, Key

from kubed.asus_otel.config import HealthServer, Logs
from kubed.asus_otel.groups import ALL_GROUPS, DEFAULT_GROUPS, GROUPS, categories_for
from tests.conftest import load_settings

BASE = {
    "ASUS_OTEL_HOST": "router.example.com",
    "ASUS_OTEL_USERNAME": "admin",
    "ASUS_OTEL_PASSWORD": "hunter2",
}


def env(**extra: str) -> dict[str, str]:
    return {**BASE, **{f"ASUS_OTEL_{k}": v for k, v in extra.items()}}


def test_minimal_environment_loads():
    s = load_settings(BASE)
    assert s.interval == 30
    assert s.timeout == 10
    assert s.use_ssl is True
    assert s.verify_ssl is True
    assert s.categories == DEFAULT_GROUPS
    assert s.router_name == s.host == "router.example.com"
    assert s.password_value() == "hunter2"


def test_name_overrides_the_host_in_telemetry():
    assert load_settings(env(NAME="lab")).router_name == "lab"


def test_password_and_file_are_exclusive(tmp_path: Path):
    f = tmp_path / "pw"
    f.write_text("x")
    both = {**BASE, "ASUS_OTEL_PASSWORD_FILE": str(f)}
    with pytest.raises(ConfigError, match="ASUS_OTEL_PASSWORD"):
        load_settings(both)
    neither = {k: v for k, v in BASE.items() if k != "ASUS_OTEL_PASSWORD"}
    with pytest.raises(ConfigError, match="ASUS_OTEL_PASSWORD"):
        load_settings(neither)


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("s3cret\n", "s3cret"),
        ("s3cret\r\n", "s3cret"),
        (" s3cret \n", " s3cret "),
        ("s3cret\r", "s3cret\r"),  # a lone carriage return is the password's own
        ("s3cret\n\n", "s3cret\n"),  # one line ending only
        ("s3cret\r\n\r\n", "s3cret\r\n"),
        ("s3cret\n\r", "s3cret\n\r"),
        ("s3\rcret\n", "s3\rcret"),
    ],
)
def test_password_file_trailing_newline_is_stripped(tmp_path: Path, content, expected):
    f = tmp_path / "pw"
    f.write_bytes(content.encode())
    e = {k: v for k, v in BASE.items() if k != "ASUS_OTEL_PASSWORD"}
    e["ASUS_OTEL_PASSWORD_FILE"] = str(f)
    assert load_settings(e).password_value() == expected


def test_errors_never_quote_values():
    with pytest.raises(ConfigError) as err:
        load_settings(env(INTERVAL="abc"))
    text = str(err.value)
    assert "ASUS_OTEL_INTERVAL" in text
    assert "abc" not in text
    assert "hunter2" not in text


def test_secrets_are_hidden_in_repr():
    s = load_settings(env(PROFILES="https://user:pw0rd@pyroscope.example.com"))
    assert "hunter2" not in repr(s)
    assert "pw0rd" not in repr(s)


def test_interval_floor_and_timeout_below_interval():
    with pytest.raises(ConfigError, match="ASUS_OTEL_INTERVAL"):
        load_settings(env(INTERVAL="5"))
    with pytest.raises(ConfigError, match="ASUS_OTEL_TIMEOUT"):
        load_settings(env(INTERVAL="30", TIMEOUT="30"))


def test_categories_parse_a_comma_list():
    assert load_settings(env(CATEGORIES="wan, ports")).categories == {"wan", "ports"}
    with pytest.raises(ConfigError, match="bogus"):
        load_settings(env(CATEGORIES="wan,bogus"))


def test_export_interval_defaults_to_interval():
    assert load_settings(env(INTERVAL="45")).export_interval == 45
    assert load_settings(env(EXPORT_INTERVAL="12")).export_interval == 12


def test_log_level_is_a_logging_level_name():
    """CFG-10: a level name in any case; anything else stops the start, unquoted."""

    def level(**env: str) -> str:
        return Key("logging", Logs).read(environ=env).value.level

    assert level() == "INFO"
    assert level(ASUS_OTEL_LOG_LEVEL="debug") == "DEBUG"
    assert level(ASUS_OTEL_LOG_LEVEL=" Warn ") == "WARNING"
    with pytest.raises(ConfigError, match="ASUS_OTEL_LOG_LEVEL") as err:
        level(ASUS_OTEL_LOG_LEVEL="chatty")
    assert "chatty" not in str(err.value)


def test_health_port_is_a_port():
    """CFG-10; RUN-4: every address, since the kubelet probes the pod's own."""

    def server(**env: str) -> HealthServer:
        return Key("server", HealthServer).read(environ=env).value

    assert (server().host, server().port) == ("0.0.0.0", 8000)
    # names that a pod can have for something else
    assert server(HOST="192.0.2.1", PORT="1").port == 8000
    assert server(HOST="192.0.2.1", PORT="1").host == "0.0.0.0"
    assert server(ASUS_OTEL_HEALTH_PORT="9000").port == 9000
    with pytest.raises(ConfigError, match="ASUS_OTEL_HEALTH_PORT"):
        server(ASUS_OTEL_HEALTH_PORT="0")


def test_client_hold_defaults_to_two_minutes_and_zero_turns_it_off():
    """CFG-13."""
    assert load_settings(BASE).client_hold == 120
    assert load_settings(env(CLIENT_HOLD="0")).client_hold == 0
    with pytest.raises(ConfigError, match="ASUS_OTEL_CLIENT_HOLD"):
        load_settings(env(CLIENT_HOLD="-1"))


def test_missing_required_names_the_variable():
    with pytest.raises(ConfigError, match="ASUS_OTEL_HOST"):
        load_settings({k: v for k, v in BASE.items() if k != "ASUS_OTEL_HOST"})


def test_environ_argument_ignores_the_process_environment(monkeypatch):
    monkeypatch.setenv("ASUS_OTEL_INTERVAL", "99")
    assert load_settings(BASE).interval == 30


def test_groups_cover_met_1():
    met_1 = (
        "router system temperature traffic wan ports clients client vpn speedtest wlan"
    )
    assert set(met_1.split()) == ALL_GROUPS
    assert ALL_GROUPS - {"client"} == DEFAULT_GROUPS
    assert set(GROUPS) == ALL_GROUPS


def test_categories_for_always_includes_router_once_in_order():
    cats = categories_for(["wan", "clients", "client"])
    assert cats == (
        AsusData.FIRMWARE,
        AsusData.BOOTTIME,
        AsusData.WAN,
        AsusData.CLIENTS,
    )
    assert categories_for([]) == GROUPS["router"]
