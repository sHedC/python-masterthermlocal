"""Shared test helpers: fixtures, a fake Modbus server and a fake web API."""

from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any

from pymodbus.exceptions import ModbusException

from masterthermconnect.modbus import encode_value
from masterthermconnect.modbusmap import MAPPING

FIXTURES = Path(__file__).parent / "fixtures"


def load_json(name: str) -> dict[str, Any]:
    """Load a JSON fixture."""
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def fixture_registers(name: str = "pumpdata_1234_1_0.json") -> dict[str, str]:
    """Return the raw registers from an API pumpdata fixture."""
    data: dict[str, dict[str, dict[str, str]]] = load_json(name)["data"]
    var_file = next(iter(data.values()))
    return dict(next(iter(var_file.values())))


@dataclass
class FakeResult:
    """A pymodbus style response."""

    registers: list[int] = field(default_factory=list[int])
    bits: list[bool] = field(default_factory=list[bool])
    error: bool = False

    def isError(self) -> bool:  # noqa: N802 - pymodbus API
        """Return True for an error response."""
        return self.error


class FakeModbusClient:
    """A fake pymodbus client serving registers laid out by a mapping."""

    def __init__(self, registers: dict[str, str], mapping: str = "mt_0") -> None:
        """Lay out the API registers at their Modbus addresses."""
        self.holding: dict[int, int] = {}
        self.coils: dict[int, bool] = {}
        self.writes: list[tuple[str, int, Any]] = []
        self.fail = False
        self._connected = False
        reg_map = MAPPING[mapping]
        for name, value in registers.items():
            prefix, index = name.split("_")
            address = int(reg_map[prefix]["start"]) + int(index)
            encoded = encode_value(name, value)
            if reg_map[prefix]["type"] == "coil":
                self.coils[address] = bool(encoded)
            else:
                self.holding[address] = int(encoded)

    @property
    def connected(self) -> bool:
        """Connected state."""
        return self._connected

    async def connect(self) -> bool:
        """Connect, fails if fail is set."""
        self._connected = not self.fail
        return self._connected

    def close(self) -> None:
        """Close."""
        self._connected = False

    def _check(self) -> None:
        if self.fail:
            raise ModbusException("connection lost")

    async def read_holding_registers(
        self, address: int, *, count: int = 1, slave: int = 1
    ) -> FakeResult:
        """Read holding registers."""
        self._check()
        return FakeResult(
            registers=[self.holding.get(a, 0) for a in range(address, address + count)]
        )

    async def read_coils(
        self, address: int, *, count: int = 1, slave: int = 1
    ) -> FakeResult:
        """Read coils, padded to a byte like pymodbus."""
        self._check()
        bits = [self.coils.get(a, False) for a in range(address, address + count)]
        return FakeResult(bits=bits + [False] * (-len(bits) % 8))

    async def write_register(
        self, address: int, value: int, *, slave: int = 1
    ) -> FakeResult:
        """Write a holding register."""
        self._check()
        self.holding[address] = value
        self.writes.append(("hold", address, value))
        return FakeResult()

    async def write_coil(
        self, address: int, value: bool, *, slave: int = 1
    ) -> FakeResult:
        """Write a coil."""
        self._check()
        self.coils[address] = value
        self.writes.append(("coil", address, value))
        return FakeResult()


class FakeAPI:
    """A fake MasterthermAPI serving the 1234_1 fixtures."""

    calls: list[str] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Ignore the login details."""
        FakeAPI.calls = []

    async def connect(self) -> dict[str, Any]:
        """Return the modules."""
        FakeAPI.calls.append("connect")
        return load_json("login_success.json")

    async def get_device_info(self, module_id: str, unit_id: str) -> dict[str, Any]:
        """Return the pump info."""
        FakeAPI.calls.append("info")
        return load_json("pumpinfo_1234_1.json")

    async def get_device_data(
        self, module_id: str, unit_id: str, last_update_time: Any = None
    ) -> dict[str, Any]:
        """Return the pump data in the normalised varData format."""
        FakeAPI.calls.append("data")
        result = load_json("pumpdata_1234_1_0.json")
        result["data"]["varData"] = result["data"].pop("varfile_mt1_config1")
        return result

    async def set_device_data(
        self, module_id: str, unit_id: str, register: str, value: Any
    ) -> bool:
        """Accept every write."""
        FakeAPI.calls.append(f"set {register}={value}")
        return True

    def get_url(self) -> str:
        """Return the URL."""
        return "https://mastertherm.vip-it.cz"
