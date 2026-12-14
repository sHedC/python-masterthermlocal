"""Test local Modbus access and how it combines with the web API."""

from typing import Any, cast

import pytest

from masterthermconnect import controller as controller_module
from masterthermconnect.controller import MasterthermController
from masterthermconnect.exceptions import MasterthermConnectionError
from masterthermconnect.modbus import MasterthermModbus

from .conftest import FakeAPI, FakeModbusClient, fixture_registers


def make_modbus(registers: dict[str, str], mapping: str = "mt_0") -> MasterthermModbus:
    """Return a MasterthermModbus backed by a fake client."""
    return MasterthermModbus(
        "192.0.2.10", mapping, client=FakeModbusClient(registers, mapping)
    )


def get_modbus(controller: MasterthermController) -> MasterthermModbus:
    """Return the controller's private local Modbus handler."""
    return cast(
        MasterthermModbus, getattr(controller, "_MasterthermController__modbus")
    )


def use_fake_local(
    controller: MasterthermController, registers: dict[str, str], mapping: str
) -> FakeModbusClient:
    """Swap the controller's local client for a fake one."""
    modbus = get_modbus(controller)
    client = FakeModbusClient(registers, mapping)
    modbus._client = client  # pyright: ignore[reportPrivateUsage]
    return client


@pytest.fixture(autouse=True)
def fake_api(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use the fake web API."""
    monkeypatch.setattr(controller_module, "MasterthermAPI", FakeAPI)


@pytest.mark.parametrize("mapping", ["mt_0", "mt_1"])
async def test_registers_match_api_format(mapping: str) -> None:
    """Modbus registers are returned exactly as the web API returns them."""
    registers = fixture_registers()
    modbus = make_modbus(registers, mapping)

    assert await modbus.get_registers() == registers
    assert await modbus.get_register("A_3") == registers["A_3"]


async def test_negative_and_write_encoding() -> None:
    """Negative analog values and writes are encoded as signed x10."""
    registers = fixture_registers()
    registers["A_3"] = "-5.3"
    modbus = make_modbus(registers)
    client = cast(FakeModbusClient, modbus._client)  # pyright: ignore[reportPrivateUsage]

    assert await modbus.get_register("A_3") == "-5.3"

    assert await modbus.set_register("A_129", "47.5")
    assert await modbus.set_register("A_3", "-1.2")
    assert await modbus.set_register("I_50", "2")
    assert await modbus.set_register("D_3", "0")
    assert client.writes == [
        ("hold", 129, 475),
        ("hold", 3, 0x10000 - 12),
        ("hold", 5051, 2),
        ("coil", 3, False),
    ]

    with pytest.raises(ValueError):
        await modbus.set_register("A_501", "1")
    with pytest.raises(ValueError):
        await modbus.set_register("X_1", "1")


async def test_local_only_matches_api() -> None:
    """Local only gives the same normalised data as the web API."""
    api = MasterthermController("user", "pass", object(), "v1")  # type: ignore[arg-type]
    await api.connect()
    await api.refresh()
    api_data = api.get_device_data("1234", "1")

    local = MasterthermController(local_host="192.0.2.10")
    use_fake_local(local, fixture_registers(), "mt_0")
    await local.connect()
    await local.refresh()

    assert list(local.get_devices()) == ["local_1"]
    info = local.get_device_info("local", "1")
    assert info["data_source"] == "local"
    assert info["controller"] == "pco5"
    assert info["cooling"] == "0"  # I_14 = 1, B/W not reversible
    assert local.get_device_data("local", "1") == api_data
    assert FakeAPI.calls == ["connect", "info", "data"]  # only from the api one


async def test_local_only_connect_failure() -> None:
    """Local only raises if the heat pump can't be reached."""
    local = MasterthermController(local_host="192.0.2.10")
    use_fake_local(local, fixture_registers(), "mt_0").fail = True
    with pytest.raises(MasterthermConnectionError):
        await local.connect()


async def test_both_prefers_local_and_picks_mapping() -> None:
    """With both, info comes from the API, data and writes from local.

    The registers are laid out as mt_1 but no type was given, the mapping
    must be picked from the API info (regulation pco5 -> mt_0 here, so lay
    them out as mt_0 and start the controller on mt_1 to prove it switches).
    """
    controller = MasterthermController(
        "user",
        "pass",
        object(),  # type: ignore[arg-type]
        "v1",
        local_host="192.0.2.10",
    )
    modbus = get_modbus(controller)
    modbus.set_mapping("mt_1")
    client = use_fake_local(controller, fixture_registers(), "mt_0")

    await controller.connect()
    await controller.refresh()

    assert modbus.mapping == "mt_0"
    assert FakeAPI.calls == ["connect", "info"]  # No API data call.
    info = controller.get_device_info("1234", "1")
    assert info["data_source"] == "local"
    assert info["name"] != ""  # Name from the API info.

    assert await controller.set_device_data_item("1234", "1", "hp_power_state", False)
    assert client.writes == [("coil", 3, False)]
    assert "set D_3=0" not in FakeAPI.calls


async def test_falls_back_to_api() -> None:
    """If local fails, reads and writes use the API."""
    controller = MasterthermController(
        "user",
        "pass",
        object(),  # type: ignore[arg-type]
        "v1",
        local_host="192.0.2.10",
    )
    client = use_fake_local(controller, fixture_registers(), "mt_0")
    await controller.connect()
    await controller.refresh()

    client.fail = True
    client.close()
    controller.set_refresh_rate(data_refresh_seconds=0)
    await controller.refresh()
    assert controller.get_device_info("1234", "1")["data_source"] == "api"
    assert "data" in FakeAPI.calls

    assert await controller.set_device_data_item("1234", "1", "hp_power_state", True)
    assert "set D_3=1" in FakeAPI.calls

    # Recovers when local is back.
    client.fail = False
    await controller.refresh()
    assert controller.get_device_info("1234", "1")["data_source"] == "local"


async def test_diagnostics_hide_host() -> None:
    """The local IP is redacted in diagnostics."""
    local = MasterthermController(local_host="192.0.2.10")
    use_fake_local(local, fixture_registers(), "mt_0")
    await local.connect()
    await local.refresh()
    diag: dict[str, Any] = local.get_diagnostics_data()
    device = next(iter(diag.values()))
    assert device["info"]["local_host"] == "REDACTED"
    assert device["local"] == {"enabled": True, "mapping": "mt_0"}


def test_requires_all_api_details() -> None:
    """Username without password/session is an error."""
    with pytest.raises(ValueError):
        MasterthermController("user")
