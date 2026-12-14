"""Test heat pump discovery."""

import asyncio
from collections.abc import Callable
from pathlib import Path

import pytest

from masterthermconnect import discovery
from masterthermconnect.discovery import (
    default_networks,
    discover,
    find_heatpump,
    is_carel_mac,
    is_mac,
    normalize_mac,
    port_open,
    read_arp_table,
    read_route_table,
)

ARP = """IP address       HW type     Flags       HW address            Mask     Device
192.168.1.20     0x1         0x2         00:0a:5c:12:34:56     *        eth0
192.168.1.21     0x1         0x2         aa:bb:cc:dd:ee:ff     *        eth0
192.168.1.22     0x1         0x0         00:00:00:00:00:00     *        eth0
"""


def test_arp_and_oui(tmp_path: Path) -> None:
    """The ARP table is parsed and Carel MACs recognised."""
    arp = tmp_path / "arp"
    arp.write_text(ARP)
    assert read_arp_table(str(arp)) == {
        "192.168.1.20": "00:0a:5c:12:34:56",
        "192.168.1.21": "aa:bb:cc:dd:ee:ff",
    }
    assert read_arp_table(str(tmp_path / "missing")) == {}
    assert is_carel_mac("00-0A-5C-01-02-03")
    assert not is_carel_mac("aa:bb:cc:dd:ee:ff")
    assert not is_carel_mac(None)


# Default route, two VLAN sub-interfaces, a /16 on eth1, a static route to
# another VLAN, a route that is down, docker, link-local and a bad line.
ROUTE = """Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT
eth0\t00000000\t0101A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0
eth0\t0001A8C0\t00000000\t0001\t0\t0\t100\t00FFFFFF\t0\t0\t0
eth0.20\t0014A8C0\t00000000\t0001\t0\t0\t100\t00FFFFFF\t0\t0\t0
eth1\t0000000A\t00000000\t0001\t0\t0\t100\t0000FFFF\t0\t0\t0
eth0\t0024A8C0\t0101A8C0\t0003\t0\t0\t100\t00FFFFFF\t0\t0\t0
eth0\t0030A8C0\t00000000\t0000\t0\t0\t100\t00FFFFFF\t0\t0\t0
docker0\t000011AC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0
eth0\t0000FEA9\t00000000\t0001\t0\t0\t1000\t0000FFFF\t0\t0\t0
eth0\tzz\t00000000\t0001\t0\t0\t100\t00FFFFFF\t0\t0\t0
eth0\t0001A8C0
"""


def _source_ip_is(ip: str | None) -> Callable[[str], str | None]:
    """Return a fake _source_ip that always answers ip."""

    def _source_ip(target: str) -> str | None:
        return ip

    return _source_ip


def test_route_table(tmp_path: Path) -> None:
    """The route table is parsed, default and down routes left out."""
    route = tmp_path / "route"
    route.write_text(ROUTE)
    assert read_route_table(str(route)) == [
        ("eth0", "192.168.1.0/24", False),
        ("eth0.20", "192.168.20.0/24", False),
        ("eth1", "10.0.0.0/16", False),
        ("eth0", "192.168.36.0/24", True),
        ("docker0", "172.17.0.0/16", False),
        ("eth0", "169.254.0.0/16", False),
    ]
    assert read_route_table(str(tmp_path / "missing")) == []


def test_default_networks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Every local interface network is used, large ones reduced to a /24."""
    route = tmp_path / "route"
    route.write_text(ROUTE)
    monkeypatch.setattr(discovery, "ROUTE_TABLE", str(route))
    monkeypatch.setattr(
        discovery, "read_route_table", lambda: read_route_table(str(route))
    )
    monkeypatch.setattr(discovery, "_source_ip", _source_ip_is("10.0.5.7"))

    assert default_networks() == ["192.168.1.0/24", "192.168.20.0/24", "10.0.5.0/24"]
    assert default_networks(include_routes=True) == [
        "192.168.1.0/24",
        "192.168.20.0/24",
        "10.0.5.0/24",
        "192.168.36.0/24",
    ]

    # Our address is not in the large network, it is skipped.
    monkeypatch.setattr(discovery, "_source_ip", _source_ip_is("192.168.1.5"))
    assert default_networks() == ["192.168.1.0/24", "192.168.20.0/24"]


def test_default_networks_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a route table the /24 of the primary address is guessed."""
    monkeypatch.setattr(discovery, "read_route_table", list)
    monkeypatch.setattr(discovery, "_source_ip", _source_ip_is("192.168.7.9"))
    assert default_networks() == ["192.168.7.0/24"]
    monkeypatch.setattr(discovery, "_source_ip", _source_ip_is("127.0.0.1"))
    assert default_networks() == []
    monkeypatch.setattr(discovery, "_source_ip", _source_ip_is(None))
    assert default_networks() == []


async def test_discover(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """ARP Carel hosts and swept hosts are verified."""
    arp = tmp_path / "arp"
    arp.write_text(ARP)
    monkeypatch.setattr(discovery, "ARP_TABLE", str(arp))
    monkeypatch.setattr(discovery, "read_arp_table", lambda: read_arp_table(str(arp)))

    open_hosts = {"192.168.1.30", "192.168.1.31"}

    async def fake_port_open(host: str, port: int, timeout: float) -> bool:
        return host in open_hosts

    async def fake_verify(host: str, port: int = 502, **_: object):
        return {"192.168.1.20": ("mt_0", 1), "192.168.1.30": ("mt_1", 4)}.get(host)

    monkeypatch.setattr(discovery, "port_open", fake_port_open)
    monkeypatch.setattr(discovery, "verify_heatpump", fake_verify)

    found = await discover(networks=["192.168.1.0/24"])
    assert [(f.host, f.verified, f.mapping, f.hp_type) for f in found] == [
        ("192.168.1.20", True, "mt_0", 1),
        ("192.168.1.30", True, "mt_1", 4),
    ]
    assert found[0].mac == "00:0a:5c:12:34:56"

    # Default networks come from the local interfaces.
    calls: list[bool] = []

    def fake_default(include_routes: bool = False) -> list[str]:
        calls.append(include_routes)
        return ["192.168.1.0/24"]

    monkeypatch.setattr(discovery, "default_networks", fake_default)
    assert len(await discover(include_routes=True)) == 2
    assert calls == [True]

    # ARP only, no sweep.
    found = await discover(sweep=False)
    assert [f.host for f in found] == ["192.168.1.20"]

    # Too large to sweep.
    assert [f.host for f in await discover(networks=["10.0.0.0/16"])] == [
        "192.168.1.20"
    ]


async def test_port_open() -> None:
    """A real listening port is found, a closed one is not."""
    server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        assert await port_open("127.0.0.1", port, 1)
    assert not await port_open("127.0.0.1", port, 1)


def _fake_arp(
    monkeypatch: pytest.MonkeyPatch, tables: list[dict[str, str]]
) -> list[dict[str, str]]:
    """Return each ARP table in turn, the last one repeated."""
    reads: list[dict[str, str]] = []

    def _read() -> dict[str, str]:
        table = tables[min(len(reads), len(tables) - 1)]
        reads.append(table)
        return dict(table)

    monkeypatch.setattr(discovery, "read_arp_table", _read)
    return reads


def _fake_open(monkeypatch: pytest.MonkeyPatch, hosts: set[str]) -> list[str]:
    """Only hosts have the port open, return the hosts tried."""
    tried: list[str] = []

    async def _open(host: str, port: int, timeout: float) -> bool:
        tried.append(host)
        return host in hosts

    monkeypatch.setattr(discovery, "port_open", _open)
    return tried


PUMP_MAC = "00:0a:5c:12:34:56"


async def test_discover_mac_after_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Swept hosts get their MAC from the ARP table filled by connecting."""
    _fake_arp(monkeypatch, [{}, {"192.168.1.30": PUMP_MAC}])
    _fake_open(monkeypatch, {"192.168.1.30", "192.168.2.40"})

    found = await discover(networks=["192.168.1.0/24", "192.168.2.0/24"], verify=False)
    assert [(f.host, f.mac) for f in found] == [
        ("192.168.1.30", PUMP_MAC),
        ("192.168.2.40", None),  # Behind a router, no MAC.
    ]


async def test_find_heatpump_arp(monkeypatch: pytest.MonkeyPatch) -> None:
    """A MAC already in the ARP table is found without a sweep."""
    _fake_arp(monkeypatch, [{"192.168.1.50": PUMP_MAC}])
    tried = _fake_open(monkeypatch, {"192.168.1.50"})

    host = await find_heatpump("00-0A-5C-12-34-56", "192.168.1.20")
    assert host == "192.168.1.50"
    assert tried == ["192.168.1.50"]


async def test_find_heatpump_same_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """The old IP is kept if it answers with the same, or no known, MAC."""
    _fake_arp(monkeypatch, [{}, {"192.168.1.20": PUMP_MAC}])
    _fake_open(monkeypatch, {"192.168.1.20"})
    assert await find_heatpump(PUMP_MAC, "192.168.1.20") == "192.168.1.20"

    # Routed network: never a MAC, keep the IP that answers.
    _fake_arp(monkeypatch, [{}])
    assert await find_heatpump(PUMP_MAC, "192.168.1.20") == "192.168.1.20"


async def test_find_heatpump_moved(monkeypatch: pytest.MonkeyPatch) -> None:
    """The old IP is another device now, the sweep finds the new IP."""
    other = {"192.168.1.20": "aa:bb:cc:dd:ee:ff"}
    _fake_arp(monkeypatch, [{}, other, other, {**other, "192.168.1.77": PUMP_MAC}])
    _fake_open(monkeypatch, {"192.168.1.20", "192.168.1.77"})

    host = await find_heatpump(PUMP_MAC, "192.168.1.20", networks=["192.168.1.0/24"])
    assert host == "192.168.1.77"


async def test_find_heatpump_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    """None if the MAC is not on any network and the old IP is gone."""
    _fake_arp(monkeypatch, [{}])
    _fake_open(monkeypatch, set())
    assert await find_heatpump(PUMP_MAC, "192.168.1.20", networks=[]) is None


def test_is_mac() -> None:
    """MAC addresses are told apart from IPs and normalised."""
    assert is_mac("00:0A:5C:12:34:56")
    assert is_mac(" 00-0a-5c-12-34-56 ")
    assert not is_mac("00:0a-5c:12:34:56")
    assert not is_mac("172.16.36.249")
    assert not is_mac("00:0a:5c:12:34")
    assert normalize_mac(" 00-0A-5C-12-34-56") == PUMP_MAC
