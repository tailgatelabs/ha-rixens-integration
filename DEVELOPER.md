# Developer Guide

This document covers the technical architecture, entity details, and development
workflow for the Rixens Home Assistant integration.

## Architecture

```
custom_components/rixens/
├── __init__.py      # Integration setup, coordinator initialization, platform forwarding
├── api.py           # HTTP API client for device communication
├── coordinator.py   # DataUpdateCoordinator for polling device status
├── config_flow.py   # UI-based configuration flow with connection validation
├── const.py         # Domain and configuration constants
├── climate.py       # Climate entity (thermostat control)
├── sensor.py        # Sensor entities (temp, humidity, diagnostics)
├── switch.py        # Switch entities (furnace, floor heat, electric heat, hot water)
├── fan.py           # Fan entity (on/off, speed, auto preset)
├── binary_sensor.py # Connection status, heater fault
├── event.py         # Heater fault event
├── faults.py        # Fault code table and helpers
├── manifest.json    # Integration metadata
├── strings.json     # Translatable strings (source)
└── translations/    # Localized UI strings
```

## Key Patterns

- **Coordinator pattern**: `RixensCoordinator` polls the device every 8 seconds
  and distributes data to all entities
- **Entity descriptions**: Sensors and switches use dataclass descriptions with
  `value_fn` callbacks for clean state extraction
- **API client**: `RixensApi` handles HTTP communication and XML parsing, uses
  Home Assistant's shared aiohttp session
- **Entities**: All entities inherit from `CoordinatorEntity` for automatic
  updates

## Device API

The integration implements the official
[Rixens MCS7 Local HTTP API](https://rixens.com/pages/mcs7-api-guide). It
replaces Rixen's earlier Postman documentation, which is no longer online. The
manufacturer's field and command descriptions are kept as comments in `api.py`.
Where the docs differ from observed data, the integration keeps its current
behaviour; see
[#72](https://github.com/tailgatelabs/ha-rixens-integration/issues/72).

Where the integration knowingly differs from the guide, based on live data and
Rixen's answers by email (October 2026):

| Field                  | Guide                                              | Integration                                                                                   |
| ---------------------- | -------------------------------------------------- | --------------------------------------------------------------------------------------------- |
| `glycolstate`          | 0 = Warming, 1 = Up to temp                        | Also 2: 0 = not ready, 1 = ready (yellow, 120–160°F), 2 = hot (red, above 160°F), per Rixen's |
| `settings.glycol`      | Tank tier: 0 Off, 1 Warming, 2 Ready, 3 Max        | Parsed but not used: always 0 in live data, and Rixen's said it may be unused                 |
| `settings.fanspeed`    | 0–100, 999 = Auto                                  | HW2-1.209 sends `Off`, a percentage or `Auto`; 999 is also accepted                           |
| `settings.setpoint`    | Tenths of °C                                       | HW2-1.209 sends `Off` while the thermostat is off; reported as unknown                        |
| `currenthumidity`      | % RH, no scaling                                   | Tenths of % RH (217 = 21.7%)                                                                  |
| `heater1.dosingpump`   | "ECU-scaled drive value"                           | Divided by 10 for Hz. Fuel consumption and Fuel used depend on this                           |
| `settings.heatsources` | Bitmask 0–7: furnace = 4, electric = 2, engine = 1 | Not used. Live data also sets 8 for floor heat                                                |
| `heaterstate`          | 0, 10, 12, 13, 15, 20, 30, 31, 40, 200             | Also names 11, 14 and 32, seen on a user's heater                                             |

`act=2` with `val=0` sets a 0% speed rather than turning the fan off, and values
outside 0–100 are clamped (Rixen's, by email).

> "The MCS7 is a state-owned controller […] Command endpoints submit user intent
> and return 200 OK with an empty response body; confirm actual state
> transitions by polling /status.xml."

### Status Endpoint

`GET /status.xml` — Returns XML with all device state. The docs recommend
polling every 2–5 seconds for an active UI, every 10–30 seconds for background
logging, and never faster than once per second; the integration polls every 8
seconds to reduce recorder writes (#90), and refreshes about 1 second after each
command so changes show promptly.

- Cabin temperature and setpoint are in **tenths of a degree Celsius** (e.g.,
  171 = 17.1°C); flame, inlet and outlet temperatures are in **hundredths**
- `currenttemp=-9990` means no cabin sensor is connected, and any negative
  `currenthumidity` (e.g. -10 or -999) means no humidity reading; both are
  reported as unknown
- The XML includes Wi‑Fi credentials, so it is never logged
- Home Assistant handles display unit conversion based on user preferences

### Control Endpoint

`GET /interface.cgi?act=<id>&val=<int>`. Values must be base-10 integers.

| act  | Command            | Values                                                | Used by              |
| ---- | ------------------ | ----------------------------------------------------- | -------------------- |
| `1`  | Target temperature | `Math.round(°C × 10)` (75°F → 239)                    | Climate              |
| `2`  | Fan speed          | 0–100, `999` = Auto (integration sends 10–100 or 999) | Climate, Fan         |
| `3`  | Engine add heat    | 0/1                                                   | not yet (#66)        |
| `4`  | Electric heat      | 0/1                                                   | Electric heat switch |
| `5`  | Furnace            | 0/1                                                   | Furnace switch       |
| `6`  | Hot water          | 0/1                                                   | Hot water switch     |
| `7`  | Engine pre-heat    | 0/1                                                   | not yet (#66)        |
| `8`  | Fan state          | 0/1                                                   | Climate, Fan         |
| `9`  | Thermostat state   | 0/1                                                   | Climate (Off/Heat)   |
| `10` | Heated floors      | 0/1                                                   | Floor heat switch    |
| `11` | Aux                | 0/1                                                   | not yet (#66)        |

The momentary `buttons.cgi` commands (reset faults, prime fuel pump, 30-min hot
water timer) are not implemented yet
([#69](https://github.com/tailgatelabs/ha-rixens-integration/issues/69)).

## Entity Reference

### Climate Entity

- **Rixens Heater** (`climate.rixens_heater`)
  - Set target temperature (5-35°C)
  - View current temperature and humidity
  - Control HVAC mode (Off/Heat)
  - Select fan mode (Auto or 10-100% in 10% increments)
  - Choose preset modes (Away/Home/Sleep)
  - View HVAC action (Off/Idle/Heating)
  - Additional attributes show heat source states and system status

### Sensors

#### Environmental

- **Temperature** — Current room temperature (unknown if no cabin sensor)
- **Humidity** — Current room humidity (unknown if no cabin sensor)
- **Atmospheric Pressure** — Barometric pressure in hPa (used for altitude
  compensation)

#### Comfort Hot

- **Comfort Hot tank** — Tank status (`glycolstate`): Not ready (0), Ready (1,
  120–160°F, the controller's yellow dot) or Hot (2, above 160°F, red dot), as
  confirmed by Rixen's. Unknown for any other value (see
  [#72](https://github.com/tailgatelabs/ha-rixens-integration/issues/72)).

#### Heater Diagnostics

- **Battery Voltage** — RV battery voltage monitoring
- **Flame Temperature** — Burner flame temperature, to 1 °C. Disabled by default
- **Inlet Temperature** — Heater inlet coolant temperature, to 0.1 °C. Disabled
  by default
- **Outlet Temperature** — Heater outlet coolant temperature, to 0.1 °C.
  Disabled by default
- **Heater Runtime** — Total heater (ECU) operating time. Reported in minutes,
  displayed in hours by default
- **System Uptime** — When the controller last booted (timestamp, to the
  minute), so the state only changes on a reboot

#### Performance

- **PID Speed** — Current PID-controlled fan speed percentage. Disabled by
  default, no long-term statistics
- **Burner Motor** — Burner motor RPM. Disabled by default, no long-term
  statistics
- **Dosing Pump** — Fuel pump frequency in Hz. Disabled by default; Fuel
  Consumption is derived from it
- **Fuel Consumption** — Current fuel consumption rate in ml/h

#### System Information

- **Heater State** — Heater operating state (`heaterstate`): Off (0), Starting
  (cold) (10), Starting (warm) (12), Cold blow (13), Stabilizing flame (15),
  Running (20), Shutting down (30), Shutting down to standby (31), Paused (40)
  or Error (200), as documented in the guide, plus Pre-purge (11), Self-test
  (14) and Medium regulation (32), which come from an unverified Rixen's
  document (#72, #101). Other for any other value; the raw number is in the
  `raw_state` attribute. In live data, 10 and 12 are the glow and ignition phase
  (12 when the heater is still warm from a recent run), 30 is the afterrun with
  fuel off and the burner motor purging for about 95 s, and 40 comes before a
  start requested while the heater is still hot, with the burner motor near full
  speed and no fuel for about 75 s, then 12.
- **Firmware Version** — Main controller firmware version
- **Heat Firmware Version** — Heater module firmware version

### Switches

- **Furnace** — Enable/disable diesel/propane furnace heating
- **Electric Heat** — Enable/disable electric heating element
- **Floor Heat** — Enable/disable floor heating zone
- **Hot Water** — Enable/disable Hot Water mode (`cnstheat`). Existing installs
  keep the original `switch.…_continuous_heat` entity ID.

### Fan Entity

- **Fan** — On/off, manual speed (10-100%) and an `auto` preset
  - Displays actual PID speed when in auto mode (`actual_speed` attribute, not
    recorded in history)

### Binary Sensors

- **Connection** — Device connectivity status (always available, even when
  device is offline)
- **Heater fault** — Problem sensor, on while the heater is in its error state
  (`heaterstate` 200) or reports an active fault code. Attributes:
  `active_fault_code`, `active_fault_p_code`, `active_fault_class`,
  `stored_fault_codes` (F1–F5, most recent first), `heater_state`

### Heater Faults

`status.xml` reports faults in `<heater1-faults>`: `AF` is the active fault and
`F1`–`F5` are the stored faults, with `F1` the most recent. The guide says each
value is a string: `0` (no fault), `255` (bus inactive) or an Eberspächer S3
P-code such as `P000307`. P-codes are looked up directly; other numbers are
treated as the classic numeric Eberspächer fault codes.

`faults.py` takes fault names and error classes from Eberspächer's fault code
table for the **Hydronic S3 CS** (repair instructions 25.2696.95.2682.0D,
05.2020). That table lists P-codes only, so each P-code is matched to its
numeric code using the pairs published by
[Butler Technik](https://www.butlertechnik.com/eberspacher-fault-codes-for-airtronic-and-espar-hydronic-heaters).
P-codes with no published numeric code (for example water pump faults
P000250–P000259) aren't listed yet, in either form. The mapping is unconfirmed
by Rixen's
([#76](https://github.com/tailgatelabs/ha-rixens-integration/issues/76)).
Unlisted codes show as **Other fault**, and the raw code is always available as
an attribute. `255` is treated as "no data", not a fault.

Fault attributes:

- `code` — raw code: a number, or a P-code string if the controller sends one
- `p_code` — Eberspächer diagnostic code (as shown by EasyScan), e.g. `P00012A`
- `fault_class` — error class from the table: `service`, `undervoltage`,
  `overvoltage`, `fuel_supply_or_pump`, `water_circuit_or_pump`,
  `overheat_heater_locked` or `restricted_operation`

- **Active fault** (diagnostic sensor) — Named active fault, with `code`,
  `p_code` and `fault_class` attributes
- **Last fault** (diagnostic sensor) — Named most recent stored fault (F1), with
  `code`, `p_code`, `fault_class` and `stored_fault_codes` attributes
- **Heater fault** (event) — Fires `fault_detected` with `code`, `p_code`,
  `fault_class` and `fault` when a new active fault appears. A fault already
  active when Home Assistant starts does not fire; use the Heater fault binary
  sensor for that.

## Advanced Behavior

### Thermostat On/Off

The climate entity's Off/Heat mode uses the thermostat state command (`act=9`)
and follows `thermenabled`. The heat source switches are not touched, so turning
back on resumes with the same sources (#67).

### Fan Speed Intelligence

- **Auto Mode**: Displays actual PID-controlled speed from heater
- **Manual Mode**: Shows and controls configured speed setpoint

### HVAC Action States

- **Off**: Thermostat off, or no heat source enabled
- **Idle**: Heating enabled but temperature at/above setpoint
- **Heating**: Actively calling for heat and heat sources running

### Error Handling

- **Automatic Retry**: Failed API calls are retried up to 3 times with
  exponential backoff
- **Graceful Degradation**: Entities remain available with last known data for
  up to 50 seconds during network issues
- **Connection Monitoring**: Binary sensor shows real-time connection status

## Platforms Summary

| Platform      | Entities                                                                                                 |
| ------------- | -------------------------------------------------------------------------------------------------------- |
| climate       | Main thermostat (setpoint, current temp, fan modes, HVAC modes)                                          |
| sensor        | Temperature, humidity, battery voltage, flame/inlet/outlet temps, altitude, runtime, faults, diagnostics |
| switch        | Furnace, floor heat, electric heat, hot water                                                            |
| fan           | Fan (on/off, 10-100% speed, auto preset)                                                                 |
| binary_sensor | Connection status, heater fault                                                                          |
| event         | Heater fault detected                                                                                    |

## Device Compatibility

This integration works with Rixens RV heating systems that have a WiFi
connection and expose an HTTP interface on port 80.

### Tested Devices

Firmware versions known to work:

```xml
<version>HW2-1.205 2025_11_20 RIXENS</version>
<heatversion>1.06 2025-11-21 PID</heatversion>

<version>HW2-1.209 2026_07_17 RIXENS</version>
<heatversion>1.07 2026-07-09</heatversion>
```

HW2-1.209 with heat 1.07 is Rixen's latest stable release (October 2026).

Sample `status.xml` files are kept at the repository root and used as test
fixtures: `example_mcs7_status.xml` (HW2-1.205, from a real device),
`example_mcs7_status_hw2-1.208.xml` (HW2-1.208, the manufacturer's sample from
the earlier docs) and `example_mcs7_status_hw2-1.209.xml` (HW2-1.209, the
cold-start sample from the current guide). Wi‑Fi credentials are redacted.

## Adding New Controls

1. Use the documented `Command` in `api.py` (or add a parsed field)
2. Add entity description in appropriate platform file
3. Add translation key in `strings.json` and `translations/en.json`

## Contributing

For branching strategy, testing requirements, running tests, and deploying to
your Home Assistant instance, see [CONTRIBUTING.md](CONTRIBUTING.md).
