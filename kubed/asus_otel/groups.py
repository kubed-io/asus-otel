"""The metric groups (MET-1) and the router categories each one reads."""

from collections.abc import Iterable, Mapping

from asusrouter import AsusData

GROUPS: Mapping[str, tuple[AsusData, ...]] = {
    "router": (AsusData.FIRMWARE, AsusData.BOOTTIME),
    # SYSINFO reads empty on some stock firmware; it stays listed and the collector
    # retires it at start (COL-8).
    "system": (AsusData.CPU, AsusData.RAM, AsusData.SYSINFO),
    "temperature": (AsusData.TEMPERATURE,),
    "traffic": (AsusData.NETWORK,),
    "wan": (AsusData.WAN,),
    "ports": (AsusData.PORTS,),
    "clients": (AsusData.CLIENTS,),
    "client": (AsusData.CLIENTS,),
    "vpn": (
        AsusData.OPENVPN_CLIENT,
        AsusData.OPENVPN_SERVER,
        AsusData.WIREGUARD_CLIENT,
        AsusData.WIREGUARD_SERVER,
        AsusData.VPNC,
    ),
    "wlan": (AsusData.WLAN, AsusData.GWLAN),
    # empty until a speed test has run: only "not implemented" retires it (COL-8)
    "speedtest": (AsusData.SPEEDTEST_RESULT,),
}

ALL_GROUPS: frozenset[str] = frozenset(GROUPS)
DEFAULT_GROUPS: frozenset[str] = ALL_GROUPS - {"client"}


def categories_for(groups: Iterable[str]) -> tuple[AsusData, ...]:
    """Categories to read for these groups: `router`'s always, each once, in order."""
    wanted = {"router", *groups}
    seen: dict[AsusData, None] = {}
    for name, categories in GROUPS.items():
        if name in wanted:
            seen.update(dict.fromkeys(categories))
    return tuple(seen)
