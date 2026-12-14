"""Local Modbus TCP access to the heat pump controller.

Registers are returned in exactly the same format as the web API, a dict of
register name to string value, e.g. {"A_1": "32.1", "D_3": "1", "I_14": "0"},
so the same read/write maps work for both sources.
"""

import asyncio
import logging
from typing import Any

from pymodbus.client import AsyncModbusTcpClient
from pymodbus.exceptions import ModbusException

from masterthermconnect.exceptions import MasterthermConnectionError
from masterthermconnect.modbusmap import (
    DEFAULT_PORT,
    DEFAULT_UNIT_ID,
    MAPPING,
    resolve_mapping,
)

_LOGGER: logging.Logger = logging.getLogger(__name__)

# Registers per request, Modbus allows 125 registers, keep it safe for Carel.
CHUNK_SIZE = 100


def _to_signed(value: int) -> int:
    """Convert an unsigned 16 bit register value to signed."""
    return value - 0x10000 if value & 0x8000 else value


def _to_unsigned(value: int) -> int:
    """Convert a signed value to an unsigned 16 bit register value."""
    if not -0x8000 <= value <= 0xFFFF:
        raise ValueError(f"Value {value} out of 16 bit range")
    return value & 0xFFFF


def encode_value(register: str, value: Any) -> int | bool:
    """Encode an API style value for writing to a Modbus register."""
    reg_type = register.split("_")[0]
    match reg_type:
        case "A":
            return _to_unsigned(round(float(value) * 10))
        case "I":
            return _to_unsigned(int(float(value)))
        case "D":
            return bool(int(float(value)))
        case _:
            raise ValueError(f"Invalid register {register}")


class MasterthermModbus:
    """Modbus API for Mastertherm Heatpumps."""

    def __init__(
        self,
        host: str,
        mapping: str | None = None,
        port: int = DEFAULT_PORT,
        timeout: float = 3,
        client: Any = None,
    ) -> None:
        """Initialise the Modbus API.

        Args:
            host: IP address or hostname of the heat pump
            mapping: Register mapping "mt_0"/"mt_1", or controller type
                "pco5_0"/"uPC_0", default "mt_0"
            port: The Modbus TCP Port, default 502
            timeout: Request timeout in seconds
            client: Optional client to use, for testing.

        Raises:
            ValueError: Unknown mapping.

        """
        self.host = host
        self.port = port
        self.mapping = resolve_mapping(mapping)
        self._client = client or AsyncModbusTcpClient(
            host, port=port, timeout=timeout, retries=1
        )
        self._lock = asyncio.Lock()

    @property
    def connected(self) -> bool:
        """Return True if connected."""
        return bool(self._client.connected)

    def set_mapping(self, mapping: str) -> None:
        """Change the register mapping, e.g. once known from the web API."""
        self.mapping = resolve_mapping(mapping)

    async def connect(self) -> bool:
        """Connect to the Modbus server, returns True if connected."""
        try:
            return bool(await self._client.connect())
        except (ModbusException, OSError) as ex:
            _LOGGER.warning("Error connecting to Modbus %s: %s", self.host, ex)
            return False

    def close(self) -> None:
        """Close the Modbus Client connection."""
        self._client.close()

    async def _ensure_connected(self) -> None:
        if not self.connected and not await self.connect():
            raise MasterthermConnectionError(
                "modbus", f"Unable to connect to {self.host}:{self.port}"
            )

    async def _read_block(
        self, reg_type: str, address: int, count: int, unit_id: int
    ) -> list[int] | list[bool]:
        """Read a block of registers or coils."""
        try:
            if reg_type == "coil":
                result = await self._client.read_coils(
                    address, count=count, slave=unit_id
                )
            else:
                result = await self._client.read_holding_registers(
                    address, count=count, slave=unit_id
                )
        except (ModbusException, OSError) as ex:
            raise MasterthermConnectionError(
                "modbus", f"Read {reg_type} {address} failed: {ex}"
            ) from ex

        if result.isError():
            raise MasterthermConnectionError(
                "modbus", f"Read {reg_type} {address} returned error: {result}"
            )
        return result.bits[:count] if reg_type == "coil" else result.registers

    async def _read_type(self, prefix: str, unit_id: int) -> dict[str, str]:
        """Read all registers of one type, A, D or I."""
        reg_map = MAPPING[self.mapping][prefix]
        start = int(reg_map["start"])
        total = int(reg_map["count"])
        reg_type = str(reg_map["type"])

        registers: dict[str, str] = {}
        for first in range(1, total + 1, CHUNK_SIZE):
            count = min(CHUNK_SIZE, total - first + 1)
            values = await self._read_block(reg_type, start + first, count, unit_id)
            for offset, raw in enumerate(values):
                name = f"{prefix}_{first + offset}"
                if prefix == "D":
                    registers[name] = "1" if raw else "0"
                elif prefix == "A":
                    registers[name] = f"{_to_signed(int(raw)) / 10:.1f}"
                else:
                    registers[name] = str(_to_signed(int(raw)))
        return registers

    async def get_registers(self, unit_id: int = DEFAULT_UNIT_ID) -> dict[str, str]:
        """Read all A, D and I registers, in the same format as the web API.

        Raises:
            MasterthermConnectionError: Failed to connect or read.

        """
        async with self._lock:
            await self._ensure_connected()
            registers: dict[str, str] = {}
            for prefix in ("A", "D", "I"):
                registers.update(await self._read_type(prefix, unit_id))
            return registers

    async def get_register(self, register: str, unit_id: int = DEFAULT_UNIT_ID) -> str:
        """Read a single register, e.g. "A_3".

        Raises:
            MasterthermConnectionError: Failed to connect or read.
            ValueError: Invalid register.

        """
        prefix, address = self._address(register)
        reg_type = str(MAPPING[self.mapping][prefix]["type"])
        async with self._lock:
            await self._ensure_connected()
            raw = (await self._read_block(reg_type, address, 1, unit_id))[0]
        if prefix == "D":
            return "1" if raw else "0"
        if prefix == "A":
            return f"{_to_signed(int(raw)) / 10:.1f}"
        return str(_to_signed(int(raw)))

    async def set_register(
        self, register: str, value: Any, unit_id: int = DEFAULT_UNIT_ID
    ) -> bool:
        """Write a value to a register, value as it appears in the API e.g. "21.5".

        Returns:
            bool: True if the write succeeded.

        Raises:
            MasterthermConnectionError: Failed to connect.
            ValueError: Invalid register or value.

        """
        prefix, address = self._address(register)
        reg_type = str(MAPPING[self.mapping][prefix]["type"])
        encoded = encode_value(register, value)

        async with self._lock:
            await self._ensure_connected()
            try:
                if reg_type == "coil":
                    result = await self._client.write_coil(
                        address, bool(encoded), slave=unit_id
                    )
                else:
                    result = await self._client.write_register(
                        address, int(encoded), slave=unit_id
                    )
            except (ModbusException, OSError) as ex:
                raise MasterthermConnectionError(
                    "modbus", f"Write {register} failed: {ex}"
                ) from ex

        if result.isError():
            _LOGGER.error("Write %s=%s failed: %s", register, value, result)
            return False
        return True

    def _address(self, register: str) -> tuple[str, int]:
        """Return the type prefix and Modbus address for a register name."""
        try:
            prefix, number = register.split("_")
            index = int(number)
            reg_map = MAPPING[self.mapping][prefix]
        except (ValueError, KeyError) as ex:
            raise ValueError(f"Invalid register {register}") from ex
        if not 1 <= index <= int(reg_map["count"]):
            raise ValueError(f"Register {register} out of range")
        return prefix, int(reg_map["start"]) + index
