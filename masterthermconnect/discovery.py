"""Find Mastertherm heat pumps on the local network.

Mastertherm heat pumps use a Carel controller (pCO5 / uPC) with Modbus TCP.
Discovery works in two stages:

1. Candidates: hosts in the ARP table with a Carel MAC address (fast and
   passive, Linux only) plus, optionally, every host on the local networks
   with the Modbus port open.
2. Verification: each candidate is asked for the heat pump type register
   (I_14) over Modbus to confirm it looks like a Mastertherm.

In Home Assistant it is better to use DHCP discovery with the Carel MAC prefix
in the manifest and pass the networks from the network component, see README.
"""

import asyncio
import contextlib
import ipaddress
import logging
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


def is_carel_mac(mac: str | None) -> bool:
    """Return True if the MAC address belongs to Carel."""
    return bool(mac) and mac.lower().replace("-", ":").startswith(CAREL_OUI)


def default_networks() -> list[str]:
    """Guess the local network as the /24 of the primary interface address.

    No packets are sent, connecting a UDP socket only selects the route.
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("192.0.2.1", 9))  # TEST-NET-1, never routed
            local_ip = sock.getsockname()[0]
    except OSError:
        return []
    if local_ip.startswith("127."):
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
) -> list[DiscoveredHeatPump]:
    """Find heat pumps on the local network.

    Args:
        networks: Networks to sweep e.g. ["192.168.1.0/24"], default is the
            /24 of the primary interface.
        port: The Modbus TCP port.
        sweep: If False only the ARP table is used.
        timeout: TCP connect timeout per host.
        concurrency: Maximum simultaneous connection attempts.
        verify: Confirm each candidate with a Modbus read.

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
        for net in networks if networks is not None else default_networks():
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
