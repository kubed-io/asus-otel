"""When a client is connected (MET-11): one rule for the meters, the events and the
collector's client hold (COL-15)."""

from __future__ import annotations

from asusrouter.modules.client import AsusClient
from asusrouter.modules.connection import ConnectionState, ConnectionType

CONNECTION_TYPES = {
    ConnectionType.WIRED: "wired",
    ConnectionType.WLAN_2G: "wifi_2ghz",
    ConnectionType.WLAN_5G: "wifi_5ghz",
    ConnectionType.WLAN_5G2: "wifi_5ghz2",
    ConnectionType.WLAN_6G: "wifi_6ghz",
    ConnectionType.DISCONNECTED: "disconnected",
}


def connection_type(client: AsusClient) -> str | None:
    """The client's connection as MET-11 names it (`wired`, `wifi_2ghz`, …)."""
    return CONNECTION_TYPES.get(getattr(client.connection, "type", None))


def is_connected(client: AsusClient) -> bool:
    """Connected, over a connection MET-11 names: a client the library calls connected
    with no such connection is not counted, observed online or announced as joining."""
    over = connection_type(client)
    connected = client.state is ConnectionState.CONNECTED
    return connected and over not in (None, "disconnected")
