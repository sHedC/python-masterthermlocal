"""Test the Main command."""

from click.testing import CliRunner

from masterthermconnect.__main__ import cli, parse_value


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
