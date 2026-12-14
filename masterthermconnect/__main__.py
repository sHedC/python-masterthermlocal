"""Main Program, for Testing Mainly."""

import asyncio
import configparser
import json
import logging
import shlex
import sys
from collections.abc import Awaitable
from dataclasses import dataclass, field
from typing import Any, TypeVar

import click
from aiohttp import ClientSession, ClientTimeout

from masterthermconnect import MasterthermController, __version__
from masterthermconnect.discovery import (
    DiscoveredHeatPump,
    default_networks,
    discover,
    find_heatpump,
    is_mac,
    normalize_mac,
    read_arp_table,
)
from masterthermconnect.exceptions import MasterthermError
from masterthermconnect.modbus import MasterthermModbus
from masterthermconnect.modbusmap import DEFAULT_PORT

_LOGGER: logging.Logger = logging.getLogger(__name__)
T = TypeVar("T")


@dataclass
class AppState:
    """State shared by every command."""

    config_file: str = "masterthermconnect.cfg"
    password: str | None = None
    loop: asyncio.AbstractEventLoop = field(default_factory=asyncio.new_event_loop)
    controller: MasterthermController | None = None
    session: ClientSession | None = None

    api_version: str | None = None
    username: str | None = None
    local_ip: str | None = None
    local_mac: str | None = None
    local_port: int = DEFAULT_PORT
    hp_type: str | None = None
    module_id: str | None = None
    api_configured: bool = False
    local_configured: bool = False

    def run(self, coro: Awaitable[T]) -> T:
        """Run a coroutine on the shared loop."""
        return self.loop.run_until_complete(coro)

    def load(self) -> bool:
        """Load config file; return False if there isn't one."""
        cfg = configparser.ConfigParser()
        cfg.read(self.config_file)
        if "SETUP" not in cfg:
            return False
        self.api_configured = cfg.getboolean("SETUP", "Api_Configure", fallback=False)
        self.local_configured = cfg.getboolean(
            "SETUP", "Local_Configure", fallback=False
        )
        if self.api_configured:
            self.api_version = cfg.get("API", "api_version", fallback=None)
            self.username = cfg.get("API", "username", fallback=None)
        if self.local_configured:
            local_ip = cfg.get("LOCAL", "local_ip", fallback="").strip()
            self.local_ip = None if local_ip in ("", "None") else local_ip
            mac = cfg.get("LOCAL", "mac", fallback="")
            self.local_mac = normalize_mac(mac) if mac.strip() else None
            self.local_port = cfg.getint("LOCAL", "port", fallback=DEFAULT_PORT)
            self.hp_type = cfg.get("LOCAL", "hp_type", fallback=None) or None
            self.module_id = cfg.get("LOCAL", "module_id", fallback=None) or None
        return True

    def save(self) -> None:
        """Save the current configuration, the password is never saved."""
        cfg = configparser.ConfigParser()
        cfg["SETUP"] = {
            "configured": "true",
            "Api_Configure": str(self.api_configured),
            "Local_Configure": str(self.local_configured),
        }
        if self.api_configured:
            cfg["API"] = {
                "api_version": str(self.api_version),
                "username": str(self.username),
            }
        if self.local_configured:
            cfg["LOCAL"] = {
                "local_ip": self.local_ip or "",
                "mac": self.local_mac or "",
                "port": str(self.local_port),
                "hp_type": self.hp_type or "",
                "module_id": self.module_id or "",
            }
        with open(self.config_file, "w", encoding="utf-8") as fh:
            cfg.write(fh)

    async def get_controller(self, refresh: bool = True) -> MasterthermController:
        """Build, connect and refresh the controller from the configuration."""
        if self.controller is None:
            if not (self.api_configured or self.local_configured):
                if not self.load():
                    raise click.UsageError("Not configured, run 'config' first.")

            controller = MasterthermController()
            if self.api_configured:
                if self.password is None:
                    self.password = click.prompt(
                        f"Password for {self.username}", hide_input=True
                    )
                self.session = self.session or ClientSession(
                    timeout=ClientTimeout(total=10)
                )
                await controller.enable_api(
                    str(self.username),
                    str(self.password),
                    self.session,
                    api_version=str(self.api_version),
                )
            if self.local_configured and (self.local_ip or self.local_mac):
                # With a MAC the controller finds the current IP on connect.
                await controller.enable_local(
                    self.local_ip,
                    self.hp_type,
                    port=self.local_port,
                    module_id=self.module_id,
                    mac=self.local_mac,
                )
            await controller.connect()
            self.controller = controller
            self.update_local_ip(controller.local_host)

        if refresh:
            await self.controller.refresh()
        return self.controller

    async def resolve_local_ip(self) -> None:
        """Find the heat pump by its MAC in case its IP has changed."""
        if not self.local_mac:
            return
        host = await find_heatpump(self.local_mac, self.local_ip, port=self.local_port)
        if host is None:
            click.echo(f"Heat pump {self.local_mac} not found.", err=True)
        self.update_local_ip(host)

    def update_local_ip(self, host: str | None) -> None:
        """Use the IP the heat pump was found at, saving it if it moved."""
        if host is None or host == self.local_ip:
            return
        if self.local_ip is None:
            click.echo(f"Heat pump {self.local_mac} found at {host}.", err=True)
            self.local_ip = host
            return
        click.echo(f"Heat pump moved from {self.local_ip} to {host}.", err=True)
        self.local_ip = host
        self.save()

    def capture_mac(self) -> None:
        """Remember the heat pump MAC from the ARP table, if it is there."""
        if self.local_ip and not self.local_mac:
            self.local_mac = read_arp_table().get(self.local_ip)

    async def close(self) -> None:
        """Close the connections."""
        if self.controller:
            self.controller.close()
        if self.session:
            await self.session.close()


pass_state = click.make_pass_decorator(AppState)


def echo_json(data: Any) -> None:
    """Print data as JSON."""
    click.echo(json.dumps(data, indent=2, default=str))


def parse_value(value: str) -> bool | int | float:
    """Parse a value from the command line."""
    if value.lower() in ("true", "on"):
        return True
    if value.lower() in ("false", "off"):
        return False
    try:
        return int(value)
    except ValueError:
        return float(value)


async def _scan(
    timeout: float, networks: list[str] | None = None, include_routes: bool = False
) -> list[DiscoveredHeatPump]:
    if networks is None:
        networks = default_networks(include_routes)
    click.echo(
        f"Searching {', '.join(networks) or 'the ARP table'} for heat pumps, "
        "this may take a few seconds."
    )
    found = await discover(networks=networks, timeout=timeout)
    for i, pump in enumerate(found, 1):
        detail = (
            f"mapping {pump.mapping}, hp_type {pump.hp_type}"
            if pump.verified
            else "not verified"
        )
        click.echo(f"  {i}: {pump.host}:{pump.port} mac {pump.mac or '-'} ({detail})")
    if not found:
        click.echo("  No heat pumps found.")
    return found


# ---------------------------------------------------------------- commands
@click.command()
@pass_state
def config(state: AppState) -> None:
    """Configure the web API and/or local connection and optionally save it."""
    state.controller = None
    state.api_configured = click.confirm("Configure the online API?", default=True)
    if state.api_configured:
        version = click.prompt(
            "App version: 1 = MasterTherm (<2022), 2 = MasterTherm Touch (>2022)",
            type=click.Choice(["1", "2"]),
        )
        state.api_version = "v1" if version == "1" else "v2"
        state.username = click.prompt("Username")
        state.password = click.prompt("Password", hide_input=True)

    state.local_configured = click.confirm("Configure local access?", default=True)
    if state.local_configured:
        state.local_ip = None
        state.local_mac = None
        if click.confirm("Search the network for the heat pump?", default=True):
            extra = click.prompt(
                "Other networks/VLANs to search, comma separated e.g. "
                "192.168.20.0/24 (blank for only the local networks)",
                default="",
                show_default=False,
            )
            networks = default_networks() + [
                n.strip() for n in extra.split(",") if n.strip()
            ]
            try:
                found = state.run(_scan(1.0, networks))
            except ValueError as ex:
                click.echo(f"Invalid network: {ex}")
                found = []
            if found:
                choice = click.prompt(
                    "Select heat pump (0 to enter manually)",
                    type=click.IntRange(0, len(found)),
                    default=1,
                )
                if choice:
                    state.local_ip = found[choice - 1].host
                    state.local_mac = found[choice - 1].mac
                    state.hp_type = found[choice - 1].mapping
        if state.local_ip is None:
            address = click.prompt("Heat pump IP or MAC address").strip()
            if is_mac(address):
                state.local_mac = normalize_mac(address)
            else:
                state.local_ip = address

        if not state.api_configured and state.hp_type is None:
            choice = click.prompt(
                "Controller type: 1 = pco5 (<2022), 2 = uPC (>2022)",
                type=click.Choice(["1", "2"]),
            )
            state.hp_type = "pco5_0" if choice == "1" else "uPC_0"
        elif state.api_configured:
            state.hp_type = None  # Picked from the API info.

    if not (state.api_configured or state.local_configured):
        raise click.UsageError("Nothing configured.")

    controller = state.run(state.get_controller())
    for device_id, info in controller.get_devices().items():
        click.echo(
            f"Found {device_id}: {info.get('unit_name')} "
            f"({info.get('controller')}, data from {info.get('data_source')})"
        )
    if state.local_configured:
        state.capture_mac()
        if state.local_mac:
            click.echo(
                f"Heat pump MAC {state.local_mac}, used to find it if its IP changes."
            )
        else:
            click.echo(
                "Heat pump MAC not known (it is on another VLAN/subnet), "
                "give it a fixed IP so it can always be found."
            )

    if click.confirm("Save the configuration?", default=True):
        state.save()
        click.echo(f"Saved to {state.config_file} (password not saved)")


@click.command()
@click.option("--timeout", default=1.0, show_default=True, help="Connect timeout.")
@click.option(
    "-n",
    "--network",
    "networks",
    multiple=True,
    help="Network to sweep e.g. 192.168.20.0/24, repeat for more. "
    "Default every local interface.",
)
@click.option("--routes", is_flag=True, help="Also sweep networks with a static route.")
@pass_state
def scan(
    state: AppState, timeout: float, networks: tuple[str, ...], routes: bool
) -> None:
    """Search the local networks (VLANs) for heat pumps."""
    try:
        state.run(_scan(timeout, list(networks) or None, routes))
    except ValueError as ex:
        raise click.BadParameter(str(ex), param_hint="--network") from ex


@click.command()
@pass_state
def devices(state: AppState) -> None:
    """Show the devices and their information."""
    echo_json(state.run(state.get_controller()).get_devices())


@click.command()
@click.argument("entry", required=False)
@click.option("--device", help="Device id module_unit, default the first.")
@pass_state
def data(state: AppState, entry: str | None, device: str | None) -> None:
    """Show the normalised data, or one ENTRY e.g. heating_circuits.hc0."""
    controller = state.run(state.get_controller())
    module_id, unit_id = _device(controller, device)
    if entry:
        echo_json(controller.get_device_data_item(module_id, unit_id, entry))
    else:
        echo_json(controller.get_device_data(module_id, unit_id))


@click.command()
@click.argument("names", nargs=-1)
@click.option("--host", help="Read directly from this IP, not the configuration.")
@click.option("--hp-type", help="Mapping for --host: pco5_0, uPC_0, mt_0, mt_1.")
@click.option("--unit", default=1, show_default=True, help="Unit id for --host.")
@click.option("--device", help="Device id module_unit, default the first.")
@pass_state
def registers(
    state: AppState,
    names: tuple[str, ...],
    host: str | None,
    hp_type: str | None,
    unit: int,
    device: str | None,
) -> None:
    """Show raw registers, all or NAMES e.g. A_3 D_3 I_14."""
    if host:

        async def _read() -> dict[str, str]:
            modbus = MasterthermModbus(host, hp_type)
            try:
                return await modbus.get_registers(unit)
            finally:
                modbus.close()

        regs = state.run(_read())
    else:
        controller = state.run(state.get_controller())
        regs = controller.get_device_registers(*_device(controller, device))

    echo_json({n: regs.get(n) for n in names} if names else regs)


@click.command(name="set")
@click.argument("entry")
@click.argument("value")
@click.option("--device", help="Device id module_unit, default the first.")
@pass_state
def set_(state: AppState, entry: str, value: str, device: str | None) -> None:
    """Set ENTRY e.g. heating_circuits.hc0.ambient_requested to VALUE."""
    controller = state.run(state.get_controller())
    module_id, unit_id = _device(controller, device)
    ok = state.run(
        controller.set_device_data_item(module_id, unit_id, entry, parse_value(value))
    )
    click.echo("Updated." if ok else "Update failed, check the value type.")


@click.command()
@click.option("--device", help="Device id module_unit, default the first.")
@pass_state
def compare(state: AppState, device: str | None) -> None:
    """Compare local registers with the web API, to check the mapping."""
    if not (state.api_configured or state.local_configured):
        state.load()
    if not (state.api_configured and state.local_configured):
        raise click.UsageError("Both API and local need to be configured.")
    state.run(state.resolve_local_ip())
    if not state.local_ip:
        raise click.UsageError("The heat pump IP is not known.")
    if state.password is None:
        state.password = click.prompt(f"Password for {state.username}", hide_input=True)

    async def _both() -> tuple[dict[str, Any], dict[str, Any], str]:
        # An API only controller, so the registers really come from the API.
        state.session = state.session or ClientSession(timeout=ClientTimeout(total=10))
        api_controller = MasterthermController(
            state.username, state.password, state.session, str(state.api_version)
        )
        await api_controller.connect()
        await api_controller.refresh()
        module_id, unit_id = _device(api_controller, device)
        api_regs = dict(api_controller.get_device_registers(module_id, unit_id))
        hp_type = state.hp_type
        if hp_type is None:
            info = api_controller.get_device_info(module_id, unit_id)
            hp_type = f"{info.get('controller')}_{info.get('exp')}"

        modbus = MasterthermModbus(str(state.local_ip), hp_type, port=state.local_port)
        try:
            local_regs = await modbus.get_registers(int(unit_id))
        finally:
            modbus.close()
        return api_regs, local_regs, modbus.mapping

    api_regs, local_regs, mapping = state.run(_both())
    diff = {
        k: (api_regs.get(k), local_regs.get(k))
        for k in sorted(set(api_regs) | set(local_regs))
        if api_regs.get(k) != local_regs.get(k)
    }
    click.echo(
        f"Mapping {mapping}: {len(api_regs) - len(diff)} match, {len(diff)} differ"
    )
    click.echo(
        "Some differences are expected, e.g. temperatures changing between reads."
    )
    for key, (api_value, local_value) in diff.items():
        click.echo(f"  {key}: api={api_value} local={local_value}")


def _device(controller: MasterthermController, device: str | None) -> tuple[str, str]:
    """Return the module and unit id of the requested or first device."""
    found = controller.get_devices()
    if not found:
        raise click.ClickException("No devices found.")
    device = device or next(iter(found))
    if device not in found:
        raise click.UsageError(f"Unknown device {device}, one of {list(found)}")
    info = found[device]
    return info["module_id"], info["unit_id"]


COMMANDS = (config, scan, devices, data, registers, set_, compare)


# ------------------------------------------------- one-shot CLI + the shell
@click.group()
@click.version_option(
    __version__,
    "-v",
    "--version",
    message="Mastertherm Connect CLI Tester Version: %(version)s",
)
@click.option(
    "-c",
    "--config",
    "config_file",
    default="masterthermconnect.cfg",
    show_default=True,
    type=click.Path(dir_okay=False),
    help="The configuration file to use.",
)
@click.option(
    "-p", "--password", envvar="MASTERTHERM_PASSWORD", help="The API login password."
)
@click.option("-d", "--debug", is_flag=True, help="Debug logging.")
@click.pass_context
def cli(
    ctx: click.Context, config_file: str, password: str | None, debug: bool
) -> None:
    """Mastertherm Connect CLI Tester, used for debug purposes.

    If using the API, don't ping the server too often or your IP may be blocked.
    """
    if debug:
        logging.getLogger().setLevel(logging.DEBUG)
    ctx.obj = AppState(config_file=config_file, password=password)
    ctx.call_on_close(lambda: ctx.obj.run(ctx.obj.close()))


for _cmd in COMMANDS:
    cli.add_command(_cmd)


@cli.command()
@pass_state
def shell(state: AppState) -> None:
    """Start the interactive shell."""
    # Same commands, but a group that does NOT rebuild state each line.
    repl = click.Group(commands={c.name: c for c in COMMANDS if c.name is not None})

    if not state.load():
        click.echo("No configuration found, starting setup.")
        shlex_run(repl, ["config"], state)

    click.echo("Mastertherm Connect shell. Type 'help' for commands, 'exit' to quit.")
    while True:
        try:
            line = input("$> ").strip()
        except (EOFError, KeyboardInterrupt):
            click.echo()
            break
        if not line:
            continue
        if line in ("exit", "quit"):
            break
        if line == "help":
            line = "--help"
        shlex_run(repl, shlex.split(line), state)


def shlex_run(group: click.Group, args: list[str], state: AppState) -> None:
    """Dispatch one shell line, reporting errors instead of exiting."""
    try:
        group.main(args=args, prog_name="", obj=state, standalone_mode=False)
    except click.exceptions.Exit:
        pass
    except click.Abort:
        click.echo("Aborted.")
    except click.ClickException as ex:
        ex.show()
    except MasterthermError as ex:
        click.echo(f"Error {ex.status}: {ex.message}")
    except Exception:
        _LOGGER.exception("Command failed")


def main(args: list[str] | None = None) -> None:
    """Run the CLI."""
    logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(message)s")
    cli(args=args)


if __name__ == "__main__":
    main()
