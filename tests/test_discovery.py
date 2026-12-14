"""Test heat pump discovery."""

import asyncio
from pathlib import Path

import pytest

from masterthermconnect import discovery
from masterthermconnect.discovery import (
    discover,
    is_carel_mac,
    port_open,
    read_arp_table,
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
