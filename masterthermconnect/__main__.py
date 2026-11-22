"""Main Program, for Testing Mainly."""

import asyncio
import configparser
import logging
import shlex
import sys
from collections.abc import Awaitable
from dataclasses import dataclass, field
from typing import Any, TypeVar

import click
from aiohttp import ClientSession, ClientTimeout

from masterthermconnect import MasterthermController, __version__
from masterthermconnect.modbus import MasterthermModbus

_LOGGER: logging.Logger = logging.getLogger(__name__)
T = TypeVar("T")


@dataclass
class AppState:
    """State shared by every command."""

    config_file: str = "masterthermconnect.cfg"
    password: str | None = None
    loop: asyncio.AbstractEventLoop = field(default_factory=asyncio.new_event_loop)
    controller: MasterthermController = field(default_factory=MasterthermController)
    session: ClientSession | None = None

    api_version: str | None = None
    username: str | None = None
    local_ip: str | None = None
    hp_type: str | None = None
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
            self.hp_type = cfg.get("API", "hp_type", fallback=None)
        if self.local_configured:
            self.local_ip = cfg.get("LOCAL", "local_ip", fallback=None)
            self.hp_type = cfg.get("LOCAL", "hp_type", fallback=self.hp_type)
        return True

    def save(self) -> None:
        """Save the current configuration to the config file."""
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
                "hp_type": str(self.hp_type),
            }
        if self.local_configured:
            cfg["LOCAL"] = {
                "local_ip": str(self.local_ip),
                "hp_type": str(self.hp_type),
            }
        with open(self.config_file, "w") as fh:
            cfg.write(fh)

    async def close(self) -> None:
        """Close the client API session."""
        if self.session:
            await self.session.close()


pass_state = click.make_pass_decorator(AppState)


# ---------------------------------------------------------------- commands
@click.command()
@pass_state
def config(state: AppState) -> None:
    """Configure the API / local connection and optionally save it."""
    if click.confirm("Configure the online API?", default=True):
        state.api_configured = True
        version = click.prompt(
            "App version: 1 = MasterTherm (<2022), 2 = MasterTherm Touch (>2022)",
            type=click.Choice(["1", "2"]),
        )
        state.api_version = "v1" if version == "1" else "v2"
        state.username = click.prompt("Username")
        state.password = click.prompt("Password", hide_input=True)

        state.session = ClientSession(timeout=ClientTimeout(total=10))
        state.run(
            state.controller.enable_api(
                state.username,
                state.password,
                state.session,
                api_version=state.api_version,
            )
        )
        state.run(state.controller.connect())

    if click.confirm("Configure a local IP?", default=True):
        state.local_configured = True
        state.local_ip = click.prompt("Heat pump IP address")
        if state.hp_type is None:
            choice = click.prompt(
                "Controller type: 1 = pco5, 2 = uPC", type=click.Choice(["1", "2"])
            )
            state.hp_type = "pco5_0" if choice == "1" else "uPC_0"

    if click.confirm("Save the configuration?", default=True):
        state.save()
        click.echo(f"Saved to {state.config_file}")


@click.command()
@click.argument("register", type=int)
@click.option("--host", help="Override the configured local IP.")
@pass_state
def get(state: AppState, register: int, host: str | None) -> None:
    """Read a modbus REGISTER from the heat pump."""
    host = host or state.local_ip
    if not host:
        raise click.UsageError("No local IP configured, run 'config' or pass --host.")

    async def _get() -> dict[str, Any]:
        modbus = MasterthermModbus(host, state.hp_type or "mt_0")
        await modbus.connect()
        try:
            return await modbus.get_registers(register)
        finally:
            modbus.close()

    click.echo(f"Register {register}: {state.run(_get())}")


@click.command(name="set")
@click.argument("register", type=int)
@click.argument("value", type=int)
@pass_state
def set_(state: AppState, register: int, value: int) -> None:
    """Write VALUE to a modbus REGISTER."""
    raise click.ClickException("Not implemented yet.")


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
@click.pass_context
def cli(ctx: click.Context, config_file: str, password: str | None) -> None:
    """Mastertherm Connect CLI Tester, used for debug purposes.

    If using the API, don't ping the server too often or your IP may be blocked.
    """
    ctx.obj = AppState(config_file=config_file, password=password)
    ctx.call_on_close(lambda: ctx.obj.run(ctx.obj.close()))


for _cmd in (config, get, set_):
    cli.add_command(_cmd)


@cli.command()
@pass_state
def shell(state: AppState) -> None:
    """Start the interactive shell."""
    # Same commands, but a group that does NOT rebuild state each line.
    repl = click.Group(
        commands={c.name: c for c in (config, get, set_) if c.name is not None}
    )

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
    except Exception:
        _LOGGER.exception("Command failed")


def main() -> None:
    """Run the CLI."""
    logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(message)s")
    cli()


if __name__ == "__main__":
    main()
