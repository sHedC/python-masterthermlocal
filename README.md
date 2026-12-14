# Mastertherm Connect (web API + local Modbus)

Python library for Mastertherm heat pumps. It reads and controls the heat pump
through the Mastertherm web API, directly over the local network with Modbus
TCP, or both.

Both sources give exactly the same data: the Modbus registers are read in the
web API's format (`{"A_1": "32.1", "D_3": "1", "I_14": "0", ...}`), and the
same read/write maps turn them into normalised data. Code written for the web
version, such as the Home Assistant integration, works unchanged.

| Setup | Data and writes | Device names / info |
|-------|-----------------|---------------------|
| Web only | Web API (rate limited) | Web API |
| Local only | Modbus, every refresh | From registers (circuit names, cooling from the heat pump type) |
| Both (recommended) | Modbus, falls back to the web API if local fails | Web API, also selects the local register mapping |

## Library

```python
from masterthermconnect import MasterthermController, discover

# Web only, as before
controller = MasterthermController(username, password, session, api_version="v1")

# Local only
controller = MasterthermController(local_host="192.168.1.50", local_type="pco5_0")

# Both: data comes from local, info from the web, the mapping is picked
# from the web info so local_type isn't needed
controller = MasterthermController(
    username, password, session, api_version="v2", local_host="192.168.1.50"
)

await controller.connect()
await controller.refresh()
devices = controller.get_devices()          # {"1234_1": {... "data_source": "local"}}
data = controller.get_device_data("1234", "1")
await controller.set_device_data_item("1234", "1", "hp_power_state", True)
controller.close()

# Find heat pumps on the network
for pump in await discover():               # or discover(networks=["192.168.1.0/24"])
    print(pump.host, pump.mac, pump.verified, pump.mapping)
```

Notes:

- `local_type` is `pco5_0` (before 2022) or `uPC_0` (after 2022), or the raw
  mapping `mt_0`/`mt_1`. With the web API it is detected from `regulation`/`exp`.
- If the account has more than one module, pass `local_module_id` to say which
  module is local. In local-only mode it is the device id (default `local`).
- Local reads are not rate limited. `set_refresh_rate` only limits the web API.
- Give the heat pump a fixed IP, for example a DHCP reservation.

### Discovery

1. The ARP table is checked for Carel MAC addresses (`00:0A:5C`, the controller
   maker). This is fast and passive, and works on Linux only.
2. The network of every local interface (so each VLAN the host has an address
   on) is swept for open Modbus port 502. Networks larger than 1024 addresses
   are reduced to the /24 holding the local address; loopback, link-local and
   docker/VM bridges are skipped. VLANs only reached through a router can't be
   found automatically: pass them with `networks=[...]` (CLI `--network`), or
   use `include_routes=True` (CLI `--routes`) to also sweep networks that have
   a static route. Carel MAC matching only works on directly attached VLANs,
   and the firewall must allow port 502 between VLANs.
3. Each candidate is confirmed by reading the heat pump type register `I_14`.

Each result has the heat pump MAC (`pump.mac`) when it is on a directly
attached network; behind a router only the router MAC is visible so it is
`None`. Save the MAC and use `find_heatpump(mac, last_ip)` to get the current
IP if it may have changed, it checks the ARP table first and only sweeps if
needed. The CLI saves it in the config (`mac` under `[LOCAL]`) and finds the
heat pump again automatically. A DHCP reservation is still the most reliable.

To connect by MAC give `local_mac` (or `enable_local(mac=...)`), the IP is then
optional and looked up on every `connect()`, so a reconnect follows an IP
change. `controller.local_host` is the IP in use. In the CLI `config` accepts a
MAC instead of an IP, or set `mac` under `[LOCAL]` and leave `local_ip` blank.
This only works when the heat pump is on the same VLAN as this host.

## CLI

```
python -m masterthermconnect config          # set up web and/or local, offers a network scan
python -m masterthermconnect scan            # find heat pumps on the local VLANs
python -m masterthermconnect scan -n 192.168.20.0/24 -n 192.168.30.0/24  # routed VLANs
python -m masterthermconnect devices
python -m masterthermconnect data heating_circuits.hc0
python -m masterthermconnect registers A_3 I_14
python -m masterthermconnect registers --host 192.168.1.50 --hp-type pco5_0
python -m masterthermconnect set domestic_hot_water.required_temp 47.0
python -m masterthermconnect compare         # local vs web registers, checks the mapping
python -m masterthermconnect shell
```

The password is never saved. Enter it when asked, or set
`MASTERTHERM_PASSWORD`.

## Home Assistant integration

Suggested changes to
[homeassistant-mastertherm](https://github.com/sHedC/homeassistant-mastertherm):

**manifest.json**: find the heat pump automatically when it joins the network,
and require this version:

```json
"dhcp": [{ "macaddress": "000A5C*" }],
"iot_class": "local_polling",
"requirements": ["masterthermconnect==<new version>"]
```

**config_flow.py**:

- `async_step_user`: choose web, local or both.
- `async_step_local`: call `discover(networks=...)` and offer the results, with
  manual IP entry as a fallback. Get the networks from
  `homeassistant.components.network.async_get_adapters(hass)` (IPv4 address +
  `network_prefix`).
- `async_step_dhcp(discovery_info)`: run `verify_heatpump(discovery_info.ip)`,
  `async_set_unique_id(format_mac(discovery_info.macaddress))`, then
  `_abort_if_unique_id_configured(updates={CONF_HOST: discovery_info.ip})` so
  an IP change updates the existing entry.
- For local only, store the MAC and pass it as `local_module_id`, so device ids
  stay stable.

**coordinator.py**: pass `local_host`, `local_type` and `local_module_id` to
`MasterthermController`. No other changes are needed. With local configured
the scan interval can be shorter (e.g. 30s), because local reads don't hit the
web API.

## Development

```
pip install -e .[dev]
pytest
```

`tests/test_local.py` lays out the web API fixture registers in a fake Modbus
server. It checks that local-only data is identical to web data, that writes
go to the right addresses, and that reads and writes fall back to the web API.
