"""Python API wrapper for Mastertherm Connect, web API and local Modbus."""

from masterthermconnect.__version__ import __version__
from masterthermconnect.controller import MasterthermController
from masterthermconnect.discovery import (
    DiscoveredHeatPump,
    discover,
    find_heatpump,
    verify_heatpump,
)
from masterthermconnect.exceptions import (
    MasterthermAuthenticationError,
    MasterthermConnectionError,
    MasterthermEntryNotFound,
    MasterthermError,
    MasterthermPumpError,
    MasterthermResponseFormatError,
    MasterthermServerTimeoutError,
    MasterthermTokenInvalid,
    MasterthermUnsupportedRole,
    MasterthermUnsupportedVersion,
)
from masterthermconnect.modbus import MasterthermModbus

__all__ = [
    "__version__",
    "DiscoveredHeatPump",
    "MasterthermAuthenticationError",
    "MasterthermConnectionError",
    "MasterthermController",
    "MasterthermEntryNotFound",
    "MasterthermError",
    "MasterthermModbus",
    "MasterthermPumpError",
    "MasterthermResponseFormatError",
    "MasterthermServerTimeoutError",
    "MasterthermTokenInvalid",
    "MasterthermUnsupportedRole",
    "MasterthermUnsupportedVersion",
    "discover",
    "find_heatpump",
    "verify_heatpump",
]
