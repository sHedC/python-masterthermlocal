"""Test the Main command."""

from pathlib import Path

import pytest
from click.testing import CliRunner

from masterthermconnect import __main__ as main
from masterthermconnect.__main__ import AppState, cli, parse_value
from masterthermconnect.discovery import DiscoveredHeatPump


def test_help() -> None:
    """The help lists the commands."""
    result = CliRunner().invoke(cli, ["--help"])
    assert result.exit_code == 0
    assert "Mastertherm Connect CLI Tester" in result.output
    for command in ("config", "scan", "data", "registers", "set", "compare", "shell"):
        assert command in result.output


def test_parse_value() -> None:
    """Command line values become the right types for the controller."""
    assert parse_value("true") is True
    assert parse_value("Off") is False
    assert parse_value("2") == 2
    assert parse_value("21.5") == 21.5


def test_scan_networks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Scan sweeps the given networks, or the local ones with --routes."""
    calls: list[list[str] | None] = []

    async def fake_discover(
        networks: list[str] | None = None, **_: object
    ) -> list[DiscoveredHeatPump]:
        calls.append(networks)
        return [DiscoveredHeatPump("192.168.20.5", mac="00:0a:5c:00:00:01")]

    def fake_default(include_routes: bool = False) -> list[str]:
        return ["192.168.1.0/24"] + (["10.9.0.0/24"] if include_routes else [])

    monkeypatch.setattr(main, "discover", fake_discover)
    monkeypatch.setattr(main, "default_networks", fake_default)
    runner = CliRunner()

    result = runner.invoke(cli, ["scan", "-n", "192.168.20.0/24", "-n", "10.0.0.0/24"])
    assert result.exit_code == 0, result.output
    assert "Searching 192.168.20.0/24, 10.0.0.0/24" in result.output
    assert "192.168.20.5:502" in result.output

    result = runner.invoke(cli, ["scan", "--routes"])
    assert result.exit_code == 0, result.output
    assert calls == [
        ["192.168.20.0/24", "10.0.0.0/24"],
        ["192.168.1.0/24", "10.9.0.0/24"],
    ]

    # An invalid network is a usage error.
    async def bad_discover(
        networks: list[str] | None = None, **_: object
    ) -> list[DiscoveredHeatPump]:
        raise ValueError("'nope' does not appear to be an IPv4 or IPv6 network")

    monkeypatch.setattr(main, "discover", bad_discover)
    result = runner.invoke(cli, ["scan", "-n", "nope"])
    assert result.exit_code == 2
    assert "--network" in result.output


def test_config_mac(tmp_path: Path) -> None:
    """The MAC is saved and loaded with the local config."""
    cfg = str(tmp_path / "test.cfg")
    state = AppState(config_file=cfg, local_configured=True)
    state.local_ip = "192.168.1.20"
    state.local_mac = "00:0a:5c:12:34:56"
    state.save()

    loaded = AppState(config_file=cfg)
    assert loaded.load()
    assert (loaded.local_ip, loaded.local_mac) == ("192.168.1.20", state.local_mac)

    # Older config without a MAC.
    state.local_mac = None
    state.save()
    loaded = AppState(config_file=cfg)
    loaded.load()
    assert loaded.local_mac is None


def test_resolve_local_ip(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A moved heat pump is found by MAC and the config saved."""
    found: list[str | None] = ["192.168.1.77"]

    async def fake_find(mac: str, host: str | None = None, **_: object) -> str | None:
        return found[0]

    monkeypatch.setattr(main, "find_heatpump", fake_find)
    cfg = str(tmp_path / "test.cfg")
    state = AppState(config_file=cfg, local_configured=True)
    state.local_ip = "192.168.1.20"
    state.local_mac = "00:0a:5c:12:34:56"

    state.run(state.resolve_local_ip())
    assert state.local_ip == "192.168.1.77"
    loaded = AppState(config_file=cfg)
    loaded.load()
    assert loaded.local_ip == "192.168.1.77"

    # Not found, the old IP is kept.
    found[0] = None
    state.run(state.resolve_local_ip())
    assert state.local_ip == "192.168.1.77"

    # No MAC, nothing to look up.
    found[0] = "10.0.0.1"
    state.local_mac = None
    state.run(state.resolve_local_ip())
    assert state.local_ip == "192.168.1.77"
    state.loop.close()


def test_capture_mac(monkeypatch: pytest.MonkeyPatch) -> None:
    """The MAC is taken from the ARP table after connecting."""
    monkeypatch.setattr(
        main, "read_arp_table", lambda: {"192.168.1.20": "00:0a:5c:12:34:56"}
    )
    state = AppState(local_ip="192.168.1.20")
    state.capture_mac()
    assert state.local_mac == "00:0a:5c:12:34:56"
    state.local_ip = "192.168.2.5"  # Kept, not replaced.
    state.capture_mac()
    assert state.local_mac == "00:0a:5c:12:34:56"
    state.loop.close()


def test_config_mac_only(tmp_path: Path) -> None:
    """A MAC without an IP is saved and loaded, the IP found later."""
    cfg = str(tmp_path / "test.cfg")
    state = AppState(config_file=cfg, local_configured=True)
    state.local_mac = "00:0a:5c:12:34:56"
    state.save()

    loaded = AppState(config_file=cfg)
    loaded.load()
    assert (loaded.local_ip, loaded.local_mac) == (None, state.local_mac)

    # Found for the first time, not saved until asked.
    loaded.update_local_ip("192.168.1.20")
    assert loaded.local_ip == "192.168.1.20"
    again = AppState(config_file=cfg)
    again.load()
    assert again.local_ip is None
    for s in (state, loaded, again):
        s.loop.close()
