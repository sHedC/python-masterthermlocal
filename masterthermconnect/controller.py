"""Mastertherm Controller, for handling Mastertherm Data.

Data can come from the web API, the local Modbus connection, or both. Both
sources produce the same raw registers ({"A_1": "32.1", ...}) which are then
normalised by the same read/write maps, so the output is identical whichever
source is used.

When both are enabled the local connection is used for data and writes by
default, the web API supplies the device information (names etc.) and is used
as a fallback if the local connection fails.
"""

import logging
from datetime import datetime, timedelta
from typing import Any, cast

from aiohttp import ClientSession

from masterthermconnect.__version__ import __version__
from masterthermconnect.api import MasterthermAPI
from masterthermconnect.const import CHAR_MAP, DEVICE_INFO_MAP, HC_MAP
from masterthermconnect.datamapread import DEVICE_READ_HCMAP, DEVICE_READ_MAP
from masterthermconnect.datamapwrite import DEVICE_WRITE_MAP
from masterthermconnect.exceptions import (
    MasterthermConnectionError,
    MasterthermEntryNotFound,
    MasterthermError,
    MasterthermPumpError,
)
from masterthermconnect.discovery import find_heatpump, normalize_mac
from masterthermconnect.modbus import MasterthermModbus
from masterthermconnect.modbusmap import (
    CONTROLLER_MAP,
    DEFAULT_PORT,
    DEFAULT_UNIT_ID,
    MAPPING_CONTROLLER,
)
from masterthermconnect.special import Special

_LOGGER: logging.Logger = logging.getLogger(__name__)

DEFAULT_LOCAL_MODULE_ID = "local"
SOURCE_API = "api"
SOURCE_LOCAL = "local"

# I_14 heat pump types that are reversible, i.e. can cool:
# 0=A/W, 1=B/W, 2=W/W, 3=DX/W, 4=A/W R, 5=B/W R, 6=W/W R
REVERSIBLE_HP_TYPES = ("4", "5", "6")


class MasterthermController:
    """Mastertherm Integration Controller."""

    def __init__(
        self,
        username: str | None = None,
        password: str | None = None,
        session: ClientSession | None = None,
        api_version: str = "v1",
        *,
        local_host: str | None = None,
        local_type: str | None = None,
        local_port: int = DEFAULT_PORT,
        local_module_id: str | None = None,
        local_unit_ids: list[int] | None = None,
        prefer_local: bool = True,
        local_mac: str | None = None,
    ) -> None:
        """Initialize the MasterthermController.

        Compatible with the original call (username, password, session,
        api_version), all parameters are optional so it can be used with the
        web API, local Modbus or both. The connections can also be added with
        enable_api and enable_local.

        Args:
            username: The mastertherm login username
            password: The mastertherm login password
            session: An aiohttp Client Session
            api_version: The version of the API, mainly the host
                "v1"  : Original version, data response in varfile_mt1_config1
                "v2"  : New version since 2022 response in varFileData
            local_host: IP address of the heat pump for local Modbus access
            local_type: Controller type "pco5_0", "uPC_0" or mapping "mt_0",
                "mt_1", default is from the web API info or "mt_0"
            local_port: The Modbus TCP port
            local_module_id: The web API module the local heat pump belongs
                to, needed if there is more than one module. For local only
                this is used as the device module id, default "local"
            local_unit_ids: The unit (Modbus slave) ids, local only, default [1]
            prefer_local: Use local for data when both are available.
            local_mac: MAC address of the heat pump, its IP is looked up on
                each connect so it is found if the IP changes. Only works on
                a directly attached network (same VLAN), local_host is then
                optional.

        Raises:
            MasterthermUnsupportedVersion: API Version is not supported.
            ValueError: Missing parameters or unknown local_type.

        """
        self.__api: MasterthermAPI | None = None
        self.__api_connected = False
        self.__modbus: MasterthermModbus | None = None
        self.__local_type_fixed = False
        self.__local_module_id: str | None = None
        self.__local_unit_ids: list[int] = [DEFAULT_UNIT_ID]
        self.__local_mac: str | None = None
        self.__local_settings: tuple[str | None, int] = (None, DEFAULT_PORT)
        self.__prefer_local = prefer_local
        self.__connected = False

        self.__info_update_min: int | None = None
        self.__data_update_sec: int | None = None
        self.__data_offset_sec: int | None = None
        self.__full_refresh_min: int | None = None
        self.set_refresh_rate()

        if username or password or session:
            if not (username and password and session):
                raise ValueError(
                    "Provide username, password and session together or none."
                )
            self.__api = MasterthermAPI(
                username, password, session, api_version=api_version
            )

        if local_host or local_mac:
            self.__set_local(
                local_host,
                local_type,
                local_port,
                local_module_id,
                local_unit_ids,
                local_mac,
            )

        # The device structure is held as a dictionary with the following format:
        # {
        #   "module_id_unit_id": {
        #       "last_data_update": <datetime>,
        #       "last_info_update": <datetime>,
        #       "last_full_load": <datetime>,
        #       "last_update_time": "1192282722"
        #       "data_source": "api" or "local",
        #       "info": { Various Information },
        #       "data": { Normalized Data Information },
        #       "api_info": { All Info retrieved from the API },
        #       "api_update_data": { All Updated Data since last update },
        #       "api_full_data": { Full Data including last updated },
        #   }
        # }
        self.__devices: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------ configuration
    def __set_local(
        self,
        host: str | None,
        hp_type: str | None,
        port: int,
        module_id: str | None,
        unit_ids: list[int] | None,
        mac: str | None = None,
    ) -> None:
        if not (host or mac):
            raise ValueError("Provide the heat pump host or MAC address.")
        if self.__modbus:
            self.__modbus.close()
        # With only a MAC the Modbus client is made once the IP is found.
        self.__modbus = MasterthermModbus(host, hp_type, port=port) if host else None
        self.__local_mac = normalize_mac(mac) if mac else None
        self.__local_settings = (hp_type, port)
        self.__local_type_fixed = hp_type is not None
        self.__local_module_id = module_id
        self.__local_unit_ids = unit_ids or [DEFAULT_UNIT_ID]

    async def enable_api(
        self,
        username: str,
        password: str,
        session: ClientSession,
        api_version: str = "v1",
    ) -> bool:
        """Enable the web API, call connect after.

        Raises:
            MasterthermUnsupportedVersion: API Version is not supported.

        """
        self.__api = MasterthermAPI(username, password, session, api_version)
        self.__api_connected = False
        return True

    async def enable_local(
        self,
        host: str | None = None,
        hp_type: str | None = None,
        port: int = DEFAULT_PORT,
        module_id: str | None = None,
        unit_ids: list[int] | None = None,
        mac: str | None = None,
    ) -> bool:
        """Enable local Modbus access, call connect after.

        The heat pump should have a fixed IP, e.g. a DHCP reservation.

        Args:
            host: The heat pump IP address, optional if mac is given
            hp_type: "pco5_0" (before 2022), "uPC_0" (after 2022), or the
                mapping "mt_0"/"mt_1". Default is from the web API or "mt_0".
            port: The Modbus TCP port
            module_id: The web API module this heat pump is, only needed if
                the account has more than one module. Local only it is the id.
            unit_ids: Unit (Modbus slave) ids for local only, default [1]
            mac: The heat pump MAC address, the IP is looked up from it on
                each connect, see discovery.find_heatpump. Only works on a
                directly attached network (same VLAN as this host).

        Raises:
            ValueError: Heat pump type is not supported, or no host or mac.

        """
        self.__set_local(host, hp_type, port, module_id, unit_ids, mac)
        return True

    # Original name for enable_local
    enable_modbus = enable_local

    @property
    def api_enabled(self) -> bool:
        """Return True if the web API is configured."""
        return self.__api is not None

    @property
    def local_enabled(self) -> bool:
        """Return True if local Modbus is configured."""
        return self.__modbus is not None or self.__local_mac is not None

    @property
    def local_host(self) -> str | None:
        """Return the heat pump IP in use, None if not known yet."""
        return self.__modbus.host if self.__modbus else None

    async def __resolve_local_mac(self) -> None:
        """Find the heat pump IP from its MAC, update the client if it moved."""
        if self.__local_mac is None:
            return
        current = self.__modbus.host if self.__modbus else None
        hp_type, port = self.__local_settings
        host = await find_heatpump(self.__local_mac, current, port=port)
        if host is None:
            _LOGGER.warning("Heat pump %s not found on the network", self.__local_mac)
            return
        if host == current:
            return
        _LOGGER.info("Heat pump %s is at %s", self.__local_mac, host)
        modbus = MasterthermModbus(host, hp_type, port=port)
        if self.__modbus:
            modbus.set_mapping(self.__modbus.mapping)  # Keep a learned mapping.
            self.__modbus.close()
        self.__modbus = modbus

    def close(self) -> None:
        """Close the local connection, the aiohttp session is owned by the caller."""
        if self.__modbus:
            self.__modbus.close()

    # ------------------------------------------------------------- data helpers
    def __convert_data(
        self, item_type: Any, item_value: Any, registers: dict[str, Any]
    ) -> Any:
        """Convert the data for use with Populate Data."""
        if isinstance(item_type, Special):
            special_item: Special = item_type

            if special_item.condition == Special.FIXED:
                return special_item.data_type(item_value)
            if special_item.condition == Special.NAMEARRAY:
                return "".join(CHAR_MAP[int(registers[reg])] for reg in item_value)
            if special_item.condition == Special.FORMULA:
                return special_item.evaluate(
                    item_value[0], self.__formula_values(item_value[1], registers)
                )
            return None

        # Bool needs to be converted as an int not string
        if item_type is bool:
            return bool(int(registers[item_value]))
        return item_type(registers[item_value])

    @staticmethod
    def __formula_values(items: list[Any], registers: dict[str, Any]) -> list[Any]:
        values: list[Any] = []
        for item in items:
            if item[0] is bool:
                values.append(bool(int(registers[item[1]])))
            else:
                values.append(item[0](registers[item[1]]))
        return values

    def __populate_data(
        self, device_map: dict[str, Any], registers: dict[str, Any]
    ) -> dict[str, Any]:
        """Populate the Data from the api_full_data and DeviceMap."""
        data: dict[str, Any] = {}
        for key, item in device_map.items():
            if not isinstance(item, dict):
                data[key] = self.__convert_data(item[0], item[1], registers)
            else:
                data[key] = self.__populate_data(cast(dict[str, Any], item), registers)
        return data

    def __get_hc_name(self, hc_id: int, device_key: str) -> str:
        """Build the Heating Cooling Circuit Name from the full data."""
        if HC_MAP[hc_id]["id"] not in DEVICE_READ_HCMAP:
            return "0"

        full_data = self.__devices[device_key]["api_full_data"]
        # The original also had a check for an all "-" name, but it compared
        # with "is" so never matched, kept as is so circuits stay the same.
        return "".join(
            CHAR_MAP[int(full_data[key])]
            for key in DEVICE_READ_HCMAP[HC_MAP[hc_id]["id"]]["name"][1]
        )

    def __hc_enabled(self, device_key: str) -> dict[str, Any]:
        """Enable the Pads for the devices, decoded as best as possible."""
        full_data = self.__devices[device_key]["api_full_data"]
        hc_info: dict[str, Any] = {}

        # The following check_code is used to deal with some legacy types
        version = int(full_data["I_104"])
        if version < 11:
            version = 10
        elif version <= 200:
            version = 11

        # HC's 1 to 6 are enabled if check based on the Check Code
        # the name being available and the relevant register.
        hc_optional_enabled = False
        for i in range(1, 7):
            hc_name = self.__devices[device_key]["info"][HC_MAP[i]["pad"]]
            hc_info[HC_MAP[i]["id"]] = hc_name != "" and (
                version < 11 or full_data[HC_MAP[i]["register"]] == "1"
            )
            hc_optional_enabled = hc_optional_enabled or hc_info[HC_MAP[i]["id"]]

        # Check HC 0 to see if it is enabled.
        hc_name = self.__devices[device_key]["info"][HC_MAP[0]["pad"]]
        hc_info[HC_MAP[0]["id"]] = False
        if hc_name != "":
            if version < 11:
                hc_info[HC_MAP[0]["id"]] = (
                    full_data[HC_MAP[0]["register"]] == "1"
                    and float(full_data["A_190"]) >= 0.1
                )
            else:
                hc_info[HC_MAP[0]["id"]] = not hc_optional_enabled

        return hc_info

    def __is_local(self, device: dict[str, Any]) -> bool:
        """Return True if the device can be read over the local connection."""
        return (
            self.__modbus is not None
            and device["info"]["module_id"] == self.__local_module_id
        )

    # ------------------------------------------------------------------ updates
    async def __update_api_info(self, device: dict[str, Any]) -> None:
        """Refresh the device information from the API, rate limited."""
        if self.__api is None:
            return

        last_info_update = device.get("last_info_update")
        if last_info_update is not None and datetime.now() < last_info_update + (
            timedelta(minutes=self.__info_update_min or 0)
        ):
            return

        info = device["info"]
        try:
            device_info = await self.__api.get_device_info(
                info["module_id"], info["unit_id"]
            )
        except MasterthermError as ex:
            # With local data available the info is a nice to have.
            if not self.__is_local(device):
                raise
            _LOGGER.warning("Unable to refresh device info from the API: %s", ex)
            return

        if device_info["returncode"] == "0":
            device["last_info_update"] = datetime.now()
            device["api_info"] = device_info

            # The API tells us the controller, use the right local mapping.
            controller = f"{device_info.get('regulation')}_{device_info.get('exp')}"
            if (
                self.__modbus
                and self.__is_local(device)
                and not self.__local_type_fixed
                and controller in CONTROLLER_MAP
                and self.__modbus.mapping != CONTROLLER_MAP[controller]
            ):
                _LOGGER.info("Using local mapping for controller %s", controller)
                self.__modbus.set_mapping(controller)

    async def __update_local_data(self, device: dict[str, Any]) -> bool:
        """Read the registers over Modbus, return False if it failed."""
        assert self.__modbus is not None
        try:
            registers = await self.__modbus.get_registers(
                int(device["info"]["unit_id"])
            )
        except MasterthermConnectionError as ex:
            if self.__api is None:
                raise
            _LOGGER.warning("Local read failed, falling back to the API: %s", ex)
            return False

        full = device["api_full_data"]
        device["api_update_data"] = {
            k: v for k, v in registers.items() if full.get(k) != v
        }
        full.update(registers)
        device["last_data_update"] = datetime.now()
        device["data_source"] = SOURCE_LOCAL
        device["data"]["operating_mode"] = "online"
        return True

    async def __update_api_data(self, device: dict[str, Any], full_load: bool) -> None:
        """Refresh the device data from the API, rate limited."""
        assert self.__api is not None
        module_id = device["info"]["module_id"]
        unit_id = device["info"]["unit_id"]

        # Check to see if full data load is required, always after local data
        # as the API timestamp is not kept up to date by local reads.
        if (
            "last_full_load" not in device
            or device.get("data_source") != SOURCE_API
            or datetime.now()
            >= device["last_full_load"]
            + timedelta(minutes=self.__full_refresh_min or 0)
        ):
            full_load = True

        last_data_update = None
        last_update_time: Any = 0
        if "last_data_update" in device and not full_load:
            last_data_update = device["last_data_update"]
            last_update_time = int(device["last_update_time"]) - (
                self.__data_offset_sec or 0
            )

        if last_data_update is not None and datetime.now() < last_data_update + (
            timedelta(seconds=self.__data_update_sec or 0)
        ):
            return

        try:
            device_data = await self.__api.get_device_data(
                module_id, unit_id, last_update_time=last_update_time
            )
            device["last_data_update"] = datetime.now()
            device["data_source"] = SOURCE_API
            device["data"]["operating_mode"] = "online"

            # Check that we have data, sometimes nothing is returned.
            if device_data["data"]:
                device["last_update_time"] = device_data["timestamp"]
                if full_load:
                    device["last_full_load"] = datetime.now()

                device["api_update_data"] = device_data["data"]["varData"][
                    str(unit_id).zfill(3)
                ].copy()
                device["api_full_data"].update(device["api_update_data"])

        except MasterthermPumpError as mpe:
            if mpe.status == MasterthermPumpError.OFFLINE:
                device["data"]["operating_mode"] = "offline"
            else:
                raise

    async def __get_hp_updates(self, full_load: bool = False) -> None:
        """Refresh data and information for all the devices.

        Raises:
            MasterthermConnectionError: Failed to Connect
            MasterthermAuthenticationError: Failed to Authenticate
            MasterthermUnsupportedRole: Role is not in supported roles
            MasterthermServerTimeoutError: Server Timed Out more than once.

        """
        for device in self.__devices.values():
            await self.__update_api_info(device)

            use_local = self.__is_local(device) and (
                self.__prefer_local or self.__api is None
            )
            if use_local and await self.__update_local_data(device):
                continue

            if self.__api is not None:
                await self.__update_api_data(device, full_load)

    # ---------------------------------------------------------------- public API
    async def connect(self, reload_modules: bool = False) -> bool:
        """Connect to the API and/or local heat pump.

        Args:
            reload_modules: Optional, default False, True to reload modules.

        Returns:
            connected (bool): True if connected Raises Error if not

        Raises:
            MasterthermConnectionError: Failed to Connect
            MasterthermAuthenticationError: Failed to Authenticate
            MasterthermUnsportedRole: Role is not supported by API
            MasterthermServerTimeoutError: Server Timed Out more than once.

        """
        await self.__resolve_local_mac()
        if self.__api is None and self.__modbus is None:
            if self.__local_mac:
                raise MasterthermConnectionError(
                    "modbus", f"Heat pump {self.__local_mac} not found."
                )
            raise MasterthermConnectionError("-1", "No API or local configured.")

        reload = not self.__devices or reload_modules
        if reload:
            self.__devices = {}

        if self.__api is not None:
            result = await self.__api.connect()
            self.__api_connected = True

            if reload:
                for module in result["modules"]:
                    for unit in module["config"]:
                        self.__add_device(
                            module["id"],
                            module["module_name"],
                            str(unit["mb_addr"]),
                            unit["mb_name"],
                        )

            if self.__modbus is not None and self.__local_module_id is None:
                modules = {d["info"]["module_id"] for d in self.__devices.values()}
                if len(modules) == 1:
                    self.__local_module_id = modules.pop()
                else:
                    _LOGGER.warning(
                        "Account has %s modules, set the local module_id to "
                        "use the local connection.",
                        len(modules),
                    )

        if self.__modbus is not None:
            if self.__api is None:
                self.__local_module_id = (
                    self.__local_module_id or DEFAULT_LOCAL_MODULE_ID
                )
                if reload:
                    for unit_id in self.__local_unit_ids:
                        self.__add_device(
                            self.__local_module_id,
                            "Mastertherm",
                            str(unit_id),
                            f"Heat Pump {unit_id}",
                        )

            if not await self.__modbus.connect():
                if self.__api is None:
                    raise MasterthermConnectionError(
                        "modbus", f"Unable to connect to {self.__modbus.host}"
                    )
                _LOGGER.warning(
                    "Unable to connect locally to %s, using the API.",
                    self.__modbus.host,
                )

        self.__connected = True
        return True

    def __add_device(
        self, module_id: str, module_name: str, unit_id: str, unit_name: str
    ) -> None:
        self.__devices[f"{module_id}_{unit_id}"] = {
            "last_update_time": "0",
            "info": {
                "module_id": module_id,
                "module_name": module_name,
                "unit_id": unit_id,
                "unit_name": unit_name,
            },
            "data": {},
            "api_info": {},
            "api_update_data": {},
            "api_full_data": {},
        }

    def set_refresh_rate(
        self,
        info_refresh_minutes: int = -1,
        data_refresh_seconds: int = -1,
        data_offset_seconds: int = -1,
        full_refresh_minutes: int = -1,
    ) -> None:
        """Set the Refresh Rates allowed for the web API.

        Caution should be taken as too frequent requests could cause lock-out
        on the new servers. Additionally the system seems not to update less
        than 30s. Local reads are not limited, they happen on every refresh.

        Args:
            info_refresh_minutes: Default is 30 minutes, delay between refresh of info
            data_refresh_seconds: Default is 60 seconds, delay between refresh of data
            data_offset_seconds: Default is 0, offset in the past from last update time
            full_refresh_minutes: Default is 15, minutes between full data refresh.

        """
        if info_refresh_minutes >= 0:
            self.__info_update_min = info_refresh_minutes
        elif self.__info_update_min is None:
            self.__info_update_min = 30
        if data_refresh_seconds >= 0:
            self.__data_update_sec = data_refresh_seconds
        elif self.__data_update_sec is None:
            self.__data_update_sec = 60
        if data_offset_seconds >= 0:
            self.__data_offset_sec = data_offset_seconds
        elif self.__data_offset_sec is None:
            self.__data_offset_sec = 0
        if full_refresh_minutes >= 0:
            self.__full_refresh_min = full_refresh_minutes
        elif self.__full_refresh_min is None:
            self.__full_refresh_min = 15

    def __populate_info(self, device: dict[str, Any]) -> None:
        """Populate the device info from the API info or the registers."""
        info = device["info"]
        api_info = device["api_info"]
        registers = device["api_full_data"]

        for key, item in DEVICE_INFO_MAP.items():
            if item in api_info:
                info[key] = api_info[item]

        if self.__modbus is not None and self.__is_local(device):
            regulation, exp = MAPPING_CONTROLLER[self.__modbus.mapping]
            info.setdefault("controller", regulation)
            info.setdefault("exp", exp)
            info["local_host"] = self.__modbus.host
            if self.__local_mac:
                info["local_mac"] = self.__local_mac

        # Without the API we can tell if cooling is possible from the hp type.
        if "cooling" not in info and "I_14" in registers:
            info["cooling"] = "1" if registers["I_14"] in REVERSIBLE_HP_TYPES else "0"

        info["api_url"] = self.__api.get_url() if self.__api else None
        info["data_source"] = device.get("data_source")
        info["version"] = __version__

    async def refresh(self, full_load: bool = False) -> bool:
        """Refresh data and information for all the devices.

        Web API calls are restricted to protect against too many calls, local
        reads are not.

        Args:
            full_load: Optional Force a full load of the data, default is false

        Returns:
            success (bool): true if loaded

        Raises:
            MasterthermConnectionError: Failed to Connect
            MasterthermAuthenticationError: Failed to Authenticate
            MasterthermUnsupportedRole: Role is not in supported roles
            MasterthermServerTimeoutError: Server Timed Out more than once.

        """
        if not self.__connected:
            return False

        await self.__get_hp_updates(full_load=full_load)

        for device_id, device in self.__devices.items():
            self.__populate_info(device)
            if (
                device["data"].get("operating_mode") == "offline"
                or not device["api_full_data"]
            ):
                continue

            # Populate Device Data
            device["data"] = self.__populate_data(
                DEVICE_READ_MAP, device["api_full_data"]
            )

            # Check the Pad Names, if blank get them from the data
            for hc_id in range(0, 7):
                hc_key = HC_MAP[hc_id]["id"]
                hc_pad = HC_MAP[hc_id]["pad"]

                if device["api_info"].get(hc_pad, "") in ("", "0"):
                    device["info"][hc_pad] = self.__get_hc_name(hc_id, device_id)

                if device["info"][hc_pad] in ("", "0"):
                    device["info"][hc_pad] = HC_MAP[hc_id]["default"]

                device["data"]["heating_circuits"][hc_key]["name"] = device["info"][
                    hc_pad
                ]

            # Disable certain fields if Cooling Mode is disabled
            cooling_disabled = device["info"].get("cooling") != "1"
            if cooling_disabled:
                device["data"].pop("hp_function")
                device["data"].pop("control_curve_cooling")

            # Set if circuits are enabled or not, remove circuits not enabled.
            hc_circuits: dict[str, Any] = device["data"]["heating_circuits"]
            for hc_id, hc_enabled in self.__hc_enabled(device_id).items():
                if not hc_enabled:
                    hc_circuits.pop(hc_id)
                else:
                    hc_circuits[hc_id]["enabled"] = hc_enabled
                    if not hc_circuits[hc_id]["pad"]["enabled"]:
                        hc_circuits[hc_id].pop("pad")

                    if (
                        cooling_disabled
                        and "control_curve_cooling" in hc_circuits[hc_id]
                    ):
                        hc_circuits[hc_id].pop("control_curve_cooling")

            # Check if the Pool and Solar are enabled
            if not hc_circuits["solar"]["enabled"]:
                hc_circuits.pop("solar")
            if not hc_circuits["pool"]["enabled"]:
                hc_circuits.pop("pool")

            # Remove the Domestic Hot Water if the feature is disabled.
            if not device["data"]["domestic_hot_water"]["enabled"]:
                device["data"].pop("domestic_hot_water")

            # Filter the Fan/ Brine and Water Pumps based on HP Type
            # 0=A/W, 1=B/W, 2=W/W, 3=DX/W, 4=A/W R, 5=B/W R, 6=W/W R
            data = device["data"]
            if data["hp_type"] not in [0, 4]:
                data.pop("fan_running")
            if data["hp_type"] not in [1, 2, 3, 5, 6]:
                data.pop("brine_pump_running")

        return True

    def get_devices(self) -> dict[str, Any]:
        """Return a List of the Devices with plus information.

        Returns:
            devices (dict): All the devices associated with the login

        """
        return {device_id: d["info"] for device_id, d in self.__devices.items()}

    def get_device_info(self, module_id: str, unit_id: str) -> dict[str, Any]:
        """Get the Information for a specific device."""
        device = self.__devices.get(f"{module_id}_{unit_id}")
        return device["info"] if device else {}

    def get_device_registers(
        self, module_id: str, unit_id: str, last_updated: bool = False
    ) -> dict[str, Any]:
        """Get the Device Register Data.

        Args:
            module_id: The id of the module
            unit_id: the id fo the unit
            last_updated: Optional, true to return only the last updated data

        """
        device = self.__devices.get(f"{module_id}_{unit_id}")
        if not device:
            return {}
        return device["api_update_data" if last_updated else "api_full_data"]

    def get_device_data(self, module_id: str, unit_id: str) -> dict[str, Any]:
        """Get the Device Normalised Data."""
        device = self.__devices.get(f"{module_id}_{unit_id}")
        return device["data"] if device else {}

    def get_device_data_item(self, module_id: str, unit_id: str, entry: str) -> Any:
        """Get the Device Data Item based on the dot notation.

        Args:
            module_id: The id of the module
            unit_id:   The id of the unit
            entry:     The entry using dot notation, e.g. hp_power_state
                       or heating_circuits.hc0.on

        Raises:
            MasterthermEntryNotFound - Entry is not valid.

        """
        data = self.get_device_data(module_id, unit_id)
        keys = entry.split(".")
        for key in keys[:-1]:
            if key not in data:
                raise MasterthermEntryNotFound("401", f"{key} in {entry} not found.")
            data = data[key]

        if keys[-1] not in data:
            raise MasterthermEntryNotFound("401", f"{keys[-1]} in {entry} not found.")
        return data[keys[-1]]

    def get_diagnostics_data(self, hide_sensitive: bool = True) -> dict[str, Any]:
        """Get full diagnostics data hiding sensitive information by default."""
        diagnostics_data: dict[str, Any] = {}
        new_module_id = 1111
        old_module_id = ""

        for device_id, device_item in self.__devices.items():
            module_id = device_item["info"]["module_id"]
            unit_id = device_item["info"]["unit_id"]

            if module_id != old_module_id:
                old_module_id = module_id
                new_module_id = new_module_id + 1

            info = device_item["info"].copy()
            api_info = device_item["api_info"].copy()

            if hide_sensitive:
                device_id = f"{new_module_id}_{unit_id}"
                info["module_id"] = str(new_module_id)
                for key in (
                    "module_name",
                    "name",
                    "surname",
                    "latitude",
                    "longitude",
                    "place",
                    "notes",
                    "local_host",
                    "local_mac",
                ):
                    if key in info:
                        info[key] = "REDACTED"

                if api_info:
                    api_info["moduleid"] = str(new_module_id)
                    for key in (
                        "module_name",
                        "givenname",
                        "surname",
                        "password8",
                        "password9",
                        "password10",
                        "city",
                        "notes",
                        "location",
                        "latitude",
                        "longitude",
                    ):
                        if key in api_info:
                            api_info[key] = "REDACTED"

            diagnostics_data[device_id] = {
                "info": info,
                "data": device_item["data"].copy(),
                "api_info": api_info,
                "api_data": device_item["api_full_data"].copy(),
                "local": {
                    "enabled": self.__is_local(device_item),
                    "mapping": self.__modbus.mapping if self.__modbus else None,
                },
            }

        return diagnostics_data

    async def set_device_data_item(
        self, module_id: str, unit_id: str, entry: str, value: Any
    ) -> bool:
        """Set the Device Data and Update to the Mastertherm Heat Pump.

        Written locally if available, otherwise through the web API.

        Args:
            module_id: The id of the module
            unit_id:   The id of the unit
            entry:     The entry to using dot notation, e.g. hp_power_state
                       or heating_circuits.hc0.on
            value:     The value to set should be bool, str, float or int

        Returns:
            bool: True if success, False if failure

        Raises:
            MasterthermConnectionError - Failed to Connect
            MasterthermAuthenticationError - Failed to Authenticate
            MasterthermEntryNotFound - Entry is not valid.
            MasterthermServerTimeoutError - Server Timed Out more than once.

        """
        # Check the entry is in both read and write map, if not stop.
        write_map: Any = DEVICE_WRITE_MAP
        device_data = self.get_device_data(module_id, unit_id)
        keys = entry.split(".")
        for key in keys[:-1]:
            if key not in write_map or key not in device_data:
                raise MasterthermEntryNotFound("401", f"{key} in {entry} not found.")
            write_map = write_map[key]
            device_data = device_data[key]

        item = keys[-1]
        if item not in write_map or item not in device_data:
            raise MasterthermEntryNotFound("401", f"{item} in {entry} not found.")

        # Get the Register to set and prepare the value.
        entry_type, entry_value = write_map[item]
        registers = self.get_device_registers(module_id, unit_id)

        if isinstance(entry_type, Special):
            if entry_type.condition != Special.FORMULA:
                return False
            entry_reg = entry_type.evaluate(
                entry_value[0], self.__formula_values(entry_value[1], registers)
            )
            entry_type = entry_type.data_type
        else:
            entry_reg = entry_value

        _LOGGER.info(
            "Set module %s:%s property: %s, register: %s, value: %s",
            module_id,
            unit_id,
            entry,
            entry_reg,
            value,
        )

        if not isinstance(value, entry_type):
            return False
        str_value = str(int(value)) if isinstance(value, bool) else str(value)

        device = self.__devices[f"{module_id}_{unit_id}"]
        set_success: bool | None = None
        if self.__modbus is not None and self.__is_local(device):
            try:
                set_success = await self.__modbus.set_register(
                    entry_reg, str_value, int(unit_id)
                )
            except MasterthermConnectionError as ex:
                if self.__api is None:
                    raise
                _LOGGER.warning("Local write failed, using the API: %s", ex)

        if set_success is None:
            if self.__api is None:
                raise MasterthermConnectionError("-1", "No connection available.")
            set_success = await self.__api.set_device_data(
                module_id, unit_id, entry_reg, str_value
            )

        if set_success:
            registers[entry_reg] = str_value

        return set_success
