"""Find Mastertherm heat pumps on the local network.

Mastertherm heat pumps use a Carel controller (pCO5 / uPC) with Modbus TCP.
Discovery works in two stages:

1. Candidates: hosts in the ARP table with a Carel MAC address (fast and
   passive, Linux only) plus, optionally, every host on the local networks
   with the Modbus port open. By default every network the host has an
   interface on is swept, so each local VLAN; VLANs only reached through a
   router must be given, or found from static routes with include_routes.
2. Verification: each candidate is asked for the heat pump type register
   (I_14) over Modbus to confirm it looks like a Mastertherm.

In Home Assistant it is better to use DHCP discovery with the Carel MAC prefix
in the manifest and pass the networks from the network component, see README.
"""

import asyncio
import contextlib
import ipaddress
import logging
import re
import socket
from collections.abc import Iterable
from dataclasses import dataclass

from masterthermconnect.exceptions import MasterthermConnectionError
from masterthermconnect.modbus import MasterthermModbus
from masterthermconnect.modbusmap import DEFAULT_PORT, DEFAULT_UNIT_ID, MAPPING

_LOGGER: logging.Logger = logging.getLogger(__name__)

# IEEE OUI registered to Carel S.p.A., maker of the controllers.
CAREL_OUI = ("00:0a:5c",)
ARP_TABLE = "/proc/net/arp"
ROUTE_TABLE = "/proc/net/route"
MAC_PATTERN = re.compile(r"[0-9a-fA-F]{2}([:-])[0-9a-fA-F]{2}(\1[0-9a-fA-F]{2}){4}")
RTF_UP = 0x1
RTF_GATEWAY = 0x2

# Container and VM bridges, never where a heat pump lives.
IGNORED_INTERFACES = ("docker", "br-", "veth", "virbr", "cni", "flannel", "tun")

# Don't sweep anything larger than this, e.g. a /16 would take far too long.
MAX_SWEEP_HOSTS = 1024

# I_14 is the heat pump type: 0=A/W, 1=B/W, 2=W/W, 3=DX/W, 4=A/W R, 5=B/W R, 6=W/W R
HP_TYPE_REGISTER = "I_14"
VALID_HP_TYPES = range(0, 7)


@dataclass
class DiscoveredHeatPump:
    """A heat pump found on the network."""

    host: str
    port: int = DEFAULT_PORT
    mac: str | None = None
    verified: bool = False
    mapping: str | None = None  # mapping that gave a valid response
    hp_type: int | None = None


def read_arp_table(path: str = ARP_TABLE) -> dict[str, str]:
    """Return {ip: mac} from the Linux ARP table, empty if not available."""
    entries: dict[str, str] = {}
    try:
        with open(path, encoding="utf-8") as fh:
            next(fh, None)  # header
            for line in fh:
                parts = line.split()
                if len(parts) >= 4 and parts[3] != "00:00:00:00:00:00":
                    entries[parts[0]] = parts[3].lower()
    except OSError:
        pass
    return entries


def is_mac(value: str) -> bool:
    """Return True if value looks like a MAC address, e.g. 00:0A:5C:12:34:56."""
    return bool(MAC_PATTERN.fullmatch(value.strip()))


def normalize_mac(mac: str) -> str:
    """Return the MAC address lower case with colons, e.g. 00:0a:5c:12:34:56."""
    return mac.strip().lower().replace("-", ":")


def is_carel_mac(mac: str | None) -> bool:
    """Return True if the MAC address belongs to Carel."""
    return bool(mac) and normalize_mac(mac).startswith(CAREL_OUI)


def read_route_table(path: str = ROUTE_TABLE) -> list[tuple[str, str, bool]]:
    """Return [(interface, network, via_gateway)] from the Linux routing table.

    Only routes that are up are returned, the default route is left out.
    Empty if the table is not available (not Linux).
    """
    routes: list[tuple[str, str, bool]] = []
    try:
        with open(path, encoding="utf-8") as fh:
            next(fh, None)  # header
            for line in fh:
                parts = line.split()
                if len(parts) < 8:
                    continue
                try:
                    dest = socket.inet_ntoa(int(parts[1], 16).to_bytes(4, "little"))
                    mask = socket.inet_ntoa(int(parts[7], 16).to_bytes(4, "little"))
                    flags = int(parts[3], 16)
                    network = ipaddress.ip_network(f"{dest}/{mask}", strict=False)
                except ValueError:
                    continue
                if not flags & RTF_UP or network.prefixlen == 0:
                    continue
                routes.append((parts[0], str(network), bool(flags & RTF_GATEWAY)))
    except OSError:
        pass
    return routes


def _source_ip(target: str) -> str | None:
    """Return the local address used to reach target.

    No packets are sent, connecting a UDP socket only selects the route.
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect((target, 9))
            return sock.getsockname()[0]
    except OSError:
        return None


def _sweepable(network: ipaddress.IPv4Network) -> ipaddress.IPv4Network | None:
    """Return the network, or the /24 holding our address if it is too large."""
    if network.num_addresses <= MAX_SWEEP_HOSTS:
        return network
    local_ip = _source_ip(str(network.network_address + 1))
    if local_ip and ipaddress.ip_address(local_ip) in network:
        return ipaddress.IPv4Network(f"{local_ip}/24", strict=False)
    return None


def default_networks(include_routes: bool = False) -> list[str]:
    """Return the IPv4 networks of every local interface (each VLAN).

    Networks larger than MAX_SWEEP_HOSTS are reduced to the /24 holding the
    local address. Loopback, link-local and container/VM bridges are skipped.

    Args:
        include_routes: Also return networks reached through a static route
            via a gateway, e.g. other VLANs behind a router. The default route
            is never used, it says nothing about which networks exist.

    """
    networks: list[str] = []
    for iface, net, via_gateway in read_route_table():
        if via_gateway and not include_routes:
            continue
        if iface == "lo" or iface.startswith(IGNORED_INTERFACES):
            continue
        network = ipaddress.IPv4Network(net)
        if network.is_loopback or network.is_link_local or network.is_multicast:
            continue
        sweep = _sweepable(network) if not via_gateway else network
        if sweep is None or sweep.num_addresses > MAX_SWEEP_HOSTS:
            _LOGGER.debug("Skipping network %s on %s, too large", net, iface)
            continue
        if str(sweep) not in networks:
            networks.append(str(sweep))
    if networks:
        return networks

    # No routing table (not Linux), guess the /24 of the primary interface.
    local_ip = _source_ip("192.0.2.1")  # TEST-NET-1, never routed
    if not local_ip or local_ip.startswith("127."):
        return []
    return [str(ipaddress.ip_network(f"{local_ip}/24", strict=False))]


async def port_open(host: str, port: int, timeout: float) -> bool:
    """Return True if a TCP connection can be made."""
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=timeout
        )
    except (OSError, TimeoutError):
        return False
    writer.close()
    with contextlib.suppress(OSError):
        await writer.wait_closed()
    return True


async def verify_heatpump(
    host: str,
    port: int = DEFAULT_PORT,
    unit_id: int = DEFAULT_UNIT_ID,
    timeout: float = 2,
    mappings: Iterable[str] = MAPPING,
) -> tuple[str, int] | None:
    """Check the host responds like a Mastertherm, return (mapping, hp_type).

    The heat pump type register is read for each mapping in turn, the first
    with a valid value is returned. Without the web API this is a best guess
    of the mapping, the web API info is definitive.
    """
    for mapping in mappings:
        modbus = MasterthermModbus(host, mapping, port=port, timeout=timeout)
        try:
            value = int(await modbus.get_register(HP_TYPE_REGISTER, unit_id))
        except (MasterthermConnectionError, ValueError) as ex:
            _LOGGER.debug("Verify %s with %s failed: %s", host, mapping, ex)
            continue
        finally:
            modbus.close()
        if value in VALID_HP_TYPES:
            return mapping, value
    return None


async def discover(
    networks: Iterable[str] | None = None,
    port: int = DEFAULT_PORT,
    sweep: bool = True,
    timeout: float = 1.0,
    concurrency: int = 64,
    verify: bool = True,
    include_routes: bool = False,
) -> list[DiscoveredHeatPump]:
    """Find heat pumps on the local network.

    Args:
        networks: Networks to sweep e.g. ["192.168.1.0/24"], default is the
            network of every local interface, so each VLAN the host is on.
        port: The Modbus TCP port.
        sweep: If False only the ARP table is used.
        timeout: TCP connect timeout per host.
        concurrency: Maximum simultaneous connection attempts.
        verify: Confirm each candidate with a Modbus read.
        include_routes: With the default networks, also sweep networks that
            have a static route via a gateway.

    Returns:
        Heat pumps found, Carel MAC matches first.

    """
    arp = read_arp_table()
    candidates: dict[str, DiscoveredHeatPump] = {
        ip: DiscoveredHeatPump(ip, port, mac)
        for ip, mac in arp.items()
        if is_carel_mac(mac)
    }

    if sweep:
        hosts: list[str] = []
        if networks is None:
            networks = default_networks(include_routes)
        for net in networks:
            network = ipaddress.ip_network(net, strict=False)
            if network.version != 4 or network.num_addresses > MAX_SWEEP_HOSTS:
                _LOGGER.warning("Skipping network %s, too large or not IPv4", net)
                continue
            hosts.extend(str(ip) for ip in network.hosts())

        semaphore = asyncio.Semaphore(concurrency)

        async def _probe(host: str) -> str | None:
            async with semaphore:
                return host if await port_open(host, port, timeout) else None

        for host in await asyncio.gather(
            *(_probe(h) for h in hosts if h not in candidates)
        ):
            if host:
                candidates[host] = DiscoveredHeatPump(host, port, arp.get(host))

        # Connecting fills the ARP table for hosts on directly attached
        # networks, read it again to get their MAC. Hosts behind a router
        # have no MAC, the ARP table only has the router.
        arp = read_arp_table()
        for candidate in candidates.values():
            candidate.mac = candidate.mac or arp.get(candidate.host)

    found: list[DiscoveredHeatPump] = []
    for candidate in candidates.values():
        if verify:
            result = await verify_heatpump(candidate.host, candidate.port)
            if result is None:
                if not is_carel_mac(candidate.mac):
                    continue  # Some other Modbus device.
            else:
                candidate.verified = True
                candidate.mapping, candidate.hp_type = result
        found.append(candidate)

    found.sort(key=lambda c: (not c.verified, not is_carel_mac(c.mac), c.host))
    return found


async def find_heatpump(
    mac: str,
    host: str | None = None,
    networks: Iterable[str] | None = None,
    port: int = DEFAULT_PORT,
    timeout: float = 1.0,
) -> str | None:
    """Return the current IP of the heat pump with this MAC address.

    Use it when the heat pump may have a new IP, e.g. no DHCP reservation.
    The MAC is only known for heat pumps on a directly attached network
    (same VLAN as one of this host's interfaces), never behind a router.

    Args:
        mac: The heat pump MAC address, saved from an earlier discovery.
        host: The last known IP, kept if it still answers and the ARP table
            does not show another MAC for it.
        networks: Networks to sweep, default every local interface.
        port: The Modbus TCP port.
        timeout: TCP connect timeout per host.

    Returns:
        The IP, or None if the MAC was not found.

    """
    mac = normalize_mac(mac)

    def _from_arp() -> str | None:
        arp = read_arp_table()
        if host and arp.get(host) == mac:
            return host
        return next((ip for ip, m in arp.items() if m == mac), None)

    # Fast: the ARP table may already have it.
    if (ip := _from_arp()) and await port_open(ip, port, timeout):
        return ip

    # The old IP still answers, connecting puts it in the ARP table.
    if host and await port_open(host, port, timeout):
        current = read_arp_table().get(host)
        if current is None or current == mac:
            return host  # Same device, or MAC unknown (routed network).
        _LOGGER.info("%s is now %s, not %s, searching", host, current, mac)

    # Sweep the networks, then look again.
    _LOGGER.debug("Searching for %s", mac)
    for pump in await discover(networks, port, timeout=timeout, verify=False):
        if pump.mac == mac:
            return pump.host
    return None
