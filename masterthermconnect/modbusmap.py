"""Modbus Mapping Data.

Registers use the same names as the web API so the same read/write maps work
for both:
    A_1 to A_500 - Analog registers, signed, scaled x10 (e.g. outside temp)
    D_1 to D_496 - Digital registers, coils (e.g. pump on/off)
    I_1 to I_500 - Integer registers, signed (e.g. pump runtime)

The Modbus address of register X_n is MAPPING[mapping][X]["start"] + n.
"""

# The web API device info gives "regulation" and "exp", combined as
# f"{regulation}_{exp}" this selects the Modbus mapping.
#   I_405 has the serial port used 0, 1, 2, 3, 4, not sure if useful.
CONTROLLER_MAP = {
    "pco5_0": "mt_0",
    "uPC_0": "mt_1",
}

# Reverse lookup, used to fill in device info when running local only.
MAPPING_CONTROLLER = {
    "mt_0": ("pco5", "0"),
    "mt_1": ("uPC", "0"),
}

DEFAULT_MAPPING = "mt_0"
DEFAULT_PORT = 502
DEFAULT_UNIT_ID = 1

# Currently known mappings:
# mt_0 is standard firmware for the CAREL pCO5
# mt_1 looks like custom firmware for the CAREL uPC
MAPPING: dict[str, dict[str, dict[str, str | int]]] = {
    "mt_0": {
        "A": {"type": "hold", "start": 0, "count": 500},
        "D": {"type": "coil", "start": 0, "count": 496},
        "I": {"type": "hold", "start": 5001, "count": 500},
    },
    "mt_1": {
        "A": {"type": "hold", "start": 2, "count": 500},
        "D": {"type": "coil", "start": 2, "count": 496},
        "I": {"type": "hold", "start": 5003, "count": 500},
    },
}


def resolve_mapping(hp_type: str | None) -> str:
    """Resolve a controller type ("pco5_0") or mapping ("mt_0") to a mapping.

    Raises:
        ValueError: Unknown type.

    """
    if hp_type is None:
        return DEFAULT_MAPPING
    if hp_type in MAPPING:
        return hp_type
    if hp_type in CONTROLLER_MAP:
        return CONTROLLER_MAP[hp_type]
    raise ValueError(
        f"Unknown heat pump type {hp_type}, "
        f"expected one of {sorted([*MAPPING, *CONTROLLER_MAP])}"
    )
