"""API client for Rixens devices.

Implements the Rixens MCS7 Local HTTP API:
https://rixens.com/pages/mcs7-api-guide

"The MCS7 is a state-owned controller [...] Command endpoints submit user
intent and return 200 OK with an empty response body; confirm actual state
transitions by polling /status.xml." Command responses are therefore ignored
and the coordinator refreshes from status.xml instead.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from dataclasses import dataclass
from enum import IntEnum
from xml.etree import ElementTree

import aiohttp

from .const import DEVICE_FAN_AUTO, FAN_SPEED_AUTO

_LOGGER = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 10
# Attempts for a command. Status polls are not retried: the coordinator keeps
# the last data through missed polls, and retrying only adds load to a device
# that is already struggling to answer.
MAX_COMMAND_ATTEMPTS = 2
# The docs ask for no more than 1 request per second. Requests are sent one at
# a time and each starts at least this long after the previous one finished.
MIN_REQUEST_INTERVAL = 1.0  # seconds

# Raw value the device reports when no cabin sensor is connected. Humidity has
# no single value: any negative reading (e.g. -10 or -999) means not available.
NO_SENSOR_TEMP = -9990
# Raw cnstheattimerval when no Hot Water timer is running
NO_TIMER = -1

# The device does not escape "&" in strings (e.g. <infra_ssid>R&DRouter</infra_ssid>),
# which makes the XML invalid. Matches any "&" that does not start an entity.
_BARE_AMPERSAND = re.compile(r"&(?!(?:[A-Za-z]+|#[0-9]+|#x[0-9A-Fa-f]+);)")


class Command(IntEnum):
    """Command IDs for GET /interface.cgi?act=<id>&val=<int>.

    "All values must be base-10 integers. Do not send floats, decimals, or
    string booleans."
    """

    TARGET_TEMPERATURE = 1  # Target temperature (tenths °C)
    # Fan speed (0-100, 999 = Auto). 0 sets 0% (it does not turn the fan off;
    # that is FAN_STATE); values outside 0-100 are clamped, per Rixen's (#72)
    FAN_SPEED = 2
    ENGINE_ADD_HEAT = 3  # Engine add heat
    ELECTRIC_HEAT = 4  # Electric heat
    FURNACE = 5  # Furnace
    HOT_WATER = 6  # Hot water
    ENGINE_PREHEAT = 7  # Engine pre-heat
    FAN_STATE = 8  # Fan state
    THERMOSTAT_STATE = 9  # Thermostat state
    HEATED_FLOORS = 10  # Heated floors
    AUX = 11  # Aux


@dataclass
class RixensHeaterData:
    """Heater-specific data from the <heater1> element."""

    heat_on: bool  # Furnace commanded state (0 = Off, 1 = On)
    battery_voltage: float  # Supply voltage at furnace ECU. Note: Divide by 10 for V
    runtime: int  # Lifetime furnace ECU operating minutes
    pid_speed: int  # PID controller speed/effort
    flame_temp: float  # Furnace flame temperature. Note: Divide by 100 for °C
    inlet_temp: float  # Glycol inlet temperature. Note: Divide by 100 for °C
    outlet_temp: float  # Glycol outlet temperature. Note: Divide by 100 for °C
    atmospheric_pressure: float  # <altitude>: barometric pressure in hPa
    # Dosing pump (Hz). The docs only say "ECU-scaled drive value"; dividing by
    # 10 for Hz comes from observed data, see #72
    dosing_pump: float
    burner_motor: int  # Combustion air blower motor speed (RPM)
    # Eberspacher defined state (0-40, 200 error state), see HEATER_STATES
    heater_state: int
    glow_pin: int  # Glow pin drive value (ECU-scaled, e.g. 1043)
    # Furnace in preheat mode (This is an Eberspacher feature, not to be
    # confused with Rixen Preheat Engine)
    preheat: int
    # AF (active) and F1-F5 (stored). Numeric values are ints (0 = no fault,
    # 255 = bus inactive); Eberspächer P-codes such as "P000307" are strings
    faults: dict[str, int | str]


@dataclass
class RixensSettings:
    """Settings data from the <settings> element."""

    # Target cabin temperature. Note: Divide by 10 for °C
    setpoint: float | None  # None while the thermostat is off
    # "Off", a manual speed percentage (0-100) or "Auto". The docs say 999 =
    # Auto, but HW2-1.209 sends the string, see #72
    fan_speed: str
    pump_state: bool  # Circulation pump operational state (0 = Off, 1 = On)
    fan_state: bool  # Air handler fan operational state (0 = Off, 1 = On)
    # Installed hardware flags (0 = No, 1 = Yes)
    floor_enable: bool
    electric_enable: bool
    engine_enable: bool
    preheat_enable: bool
    # Aux zone mode: 0 = Disabled, 1 = Direct (UI/HTTP), 2 = External thermostat
    aux_enable: int
    fan_enabled: bool  # Air handler fan toggle state (0 = Off, 1 = On)
    therm_enabled: bool  # Thermostat toggle state (0 = Off, 1 = On)
    # Docs: "Comfort-Hot glycol tank temperature tier: 0 = Off, 1 = Warming,
    # 2 = Ready (122°F), 3 = Max (158°F)". Always 0 in live data, even with a
    # hot tank, and Rixen's said it may be unused; glycolstate is used, see #72
    glycol: int
    # Bitmask of armed heat sources: furnace = 4, electric = 2, engine = 1.
    # Live data also sets 8 for floor heat, which the docs (0-7) do not
    # cover, see #72
    heatsources: int
    # Hardware state of each heat source (0 = Off, 1 = ready, 2 = active)
    aux_src: int
    floor_src: int
    furnace_src: int
    electric_src: int
    engine_src: int
    cnst_heat: int  # Hot Water mode state (0 = Off, 1 = On)
    # Remaining Hot Water timer in seconds, None when no timer is running
    # (-1) or the firmware does not report it
    cnst_heat_timer_val: int | None


@dataclass
class RixensData:
    """Data from the root of status.xml."""

    version: str  # Hardware and firmware version string
    heat_version: str  # Heating logic version string
    uptime: int  # Controller awake time in seconds (Resets on power cycle)
    system_heat: bool  # Overall system heat state (0 = Off, 1 = On)
    # Eberspacher defined state (0-40, 200 error state), see HEATER_STATES
    heater_state: int
    zone2_state: int  # State of zone 2
    zone3_state: int  # State of zone 3
    engine_state: int  # Engine add heat enabled (0 = Off, 1 = On)
    # Glycol tank readiness. The docs say "0 = Warming, 1 = Up to temp"; live
    # data also has 2. Per Rixen's: 0 = No, 1 = Yes (yellow dot, 120-160°F),
    # 2 = Yes (red dot, above 160°F), see #72
    glycol_state: int
    # Current cabin temperature in °C, None when no sensor is connected
    current_temp: float | None
    # Current cabin humidity in %, None when no sensor is connected
    current_humidity: float | None
    heater: RixensHeaterData
    settings: RixensSettings


class RixensApiError(Exception):
    """Exception for Rixens API errors."""


class RixensConnectionError(RixensApiError):
    """Exception for connection errors."""


class RixensApi:
    """API client for Rixens devices."""

    def __init__(
        self,
        host: str,
        session: aiohttp.ClientSession,
        port: int = 80,
    ) -> None:
        """Initialize the API client."""
        self._host = host
        self._port = port
        self._session = session
        self._base_url = f"http://{host}:{port}" if port != 80 else f"http://{host}"
        self._lock = asyncio.Lock()
        self._last_request_end = -math.inf

    async def _request(self, path: str, retry: bool = True) -> str:
        """Make a request to the device, one at a time and spaced out.

        Args:
            path: API path to request
            retry: Whether to retry once on failure (default: True)

        Returns:
            Response text from the device

        Raises:
            RixensConnectionError: If every attempt fails
        """
        url = f"{self._base_url}{path}"
        attempts = MAX_COMMAND_ATTEMPTS if retry else 1

        async with self._lock:
            for attempt in range(attempts):
                await self._wait_for_turn()
                try:
                    async with asyncio.timeout(DEFAULT_TIMEOUT):
                        async with self._session.get(url) as response:
                            response.raise_for_status()
                            text = await response.text()
                except (TimeoutError, aiohttp.ClientError) as err:
                    if isinstance(err, TimeoutError):
                        error_msg = f"Timeout connecting to {url}"
                    else:
                        error_msg = f"Error connecting to {url}: {err}"

                    if attempt < attempts - 1:
                        _LOGGER.warning(
                            "%s (attempt %d/%d), retrying",
                            error_msg,
                            attempt + 1,
                            attempts,
                        )
                        continue

                    raise RixensConnectionError(
                        f"{error_msg} after {attempts} attempt(s)"
                    ) from err
                finally:
                    self._last_request_end = time.monotonic()

                if attempt > 0:
                    _LOGGER.info(
                        "Successfully connected to %s after %d retry attempt(s)",
                        url,
                        attempt,
                    )
                return text

        raise AssertionError("unreachable")  # pragma: no cover

    async def _wait_for_turn(self) -> None:
        """Sleep until MIN_REQUEST_INTERVAL has passed since the last request."""
        delay = self._last_request_end + MIN_REQUEST_INTERVAL - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)

    async def test_connection(self) -> bool:
        """Test the connection to the device."""
        try:
            await self.get_status()
            return True
        except RixensApiError:
            return False

    async def get_status(self) -> RixensData:
        """Get the current status from the device (GET /status.xml)."""
        response = await self._request("/status.xml", retry=False)
        return self._parse_status(response)

    def _parse_status(self, xml_text: str) -> RixensData:
        """Parse the status XML response.

        The XML includes Wi-Fi credentials (key, infra_pass); never log it.
        """
        try:
            root = ElementTree.fromstring(_BARE_AMPERSAND.sub("&amp;", xml_text))
        except ElementTree.ParseError as err:
            raise RixensApiError(f"Failed to parse status XML: {err}") from err

        def find(tag: str) -> ElementTree.Element:
            # A missing section parses as empty, so every field gets its default
            elem = root.find(tag)
            return elem if elem is not None else ElementTree.Element(tag)

        def get_text(parent: ElementTree.Element, tag: str, default: str = "0") -> str:
            elem = parent.find(tag)
            return elem.text if elem is not None and elem.text else default

        def get_int(parent: ElementTree.Element, tag: str, default: int = 0) -> int:
            try:
                return int(get_text(parent, tag, str(default)))
            except ValueError:
                return default

        def get_float(
            parent: ElementTree.Element, tag: str, default: float = 0.0
        ) -> float:
            try:
                return float(get_text(parent, tag, str(default)))
            except ValueError:
                return default

        def get_bool(parent: ElementTree.Element, tag: str) -> bool:
            return get_int(parent, tag) == 1

        heater1 = find("heater1")
        heater_data = RixensHeaterData(
            heat_on=get_bool(heater1, "heaton"),
            battery_voltage=get_int(heater1, "battv") / 10.0,
            runtime=get_int(heater1, "runtime"),
            pid_speed=get_int(heater1, "pidspeed"),
            flame_temp=get_int(heater1, "flametemp") / 100.0,
            inlet_temp=get_int(heater1, "inlettemp") / 100.0,
            outlet_temp=get_int(heater1, "outlettemp") / 100.0,
            atmospheric_pressure=get_float(heater1, "altitude"),
            dosing_pump=get_int(heater1, "dosingpump") / 10.0,
            burner_motor=get_int(heater1, "burnermotor"),
            heater_state=get_int(heater1, "heaterstate"),
            glow_pin=get_int(heater1, "glowpin"),
            preheat=get_int(heater1, "preheat"),
            faults={},
        )

        for fault in find("heater1-faults").findall("fault"):
            name = get_text(fault, "name", "")
            if name:
                value = get_text(fault, "value").strip()
                heater_data.faults[name] = int(value) if value.isdecimal() else value

        settings_elem = find("settings")
        fan_speed = get_text(settings_elem, "fanspeed", DEVICE_FAN_AUTO)
        # HW2-1.209 reports "Auto"; the docs specify 999 = Auto, so accept both
        if fan_speed == str(FAN_SPEED_AUTO):
            fan_speed = DEVICE_FAN_AUTO
        # Older firmware (HW2-1.205) has no cnstheattimerval
        timer_val = get_int(settings_elem, "cnstheattimerval", NO_TIMER)
        # Firmware (HW2-1.209) reports "Off" while the thermostat is off (#67)
        try:
            setpoint = int(get_text(settings_elem, "setpoint", "200")) / 10.0
        except ValueError:
            setpoint = None

        settings = RixensSettings(
            setpoint=setpoint,
            fan_speed=fan_speed,
            pump_state=get_bool(settings_elem, "pumpstate"),
            fan_state=get_bool(settings_elem, "fanstate"),
            floor_enable=get_bool(settings_elem, "floorenable"),
            electric_enable=get_bool(settings_elem, "electricenable"),
            engine_enable=get_bool(settings_elem, "engineenable"),
            preheat_enable=get_bool(settings_elem, "preheatenable"),
            aux_enable=get_int(settings_elem, "auxenable"),
            fan_enabled=get_bool(settings_elem, "fanenabled"),
            therm_enabled=get_bool(settings_elem, "thermenabled"),
            glycol=get_int(settings_elem, "glycol"),
            heatsources=get_int(settings_elem, "heatsources"),
            aux_src=get_int(settings_elem, "auxsrc"),
            floor_src=get_int(settings_elem, "floorsrc"),
            furnace_src=get_int(settings_elem, "furnacesrc"),
            electric_src=get_int(settings_elem, "electricsrc"),
            engine_src=get_int(settings_elem, "enginesrc"),
            cnst_heat=get_int(settings_elem, "cnstheat"),
            cnst_heat_timer_val=None if timer_val == NO_TIMER else timer_val,
        )

        raw_temp = get_int(root, "currenttemp")
        # The docs say "% RH" with no scaling, but real data is tenths, see #72
        raw_humidity = get_int(root, "currenthumidity")

        return RixensData(
            version=get_text(root, "version", "Unknown"),
            heat_version=get_text(root, "heatversion", "Unknown"),
            uptime=get_int(root, "uptime"),
            system_heat=get_bool(root, "systemheat"),
            heater_state=get_int(root, "heaterstate"),
            zone2_state=get_int(root, "zone2state"),
            zone3_state=get_int(root, "zone3state"),
            engine_state=get_int(root, "enginestate"),
            glycol_state=get_int(root, "glycolstate"),
            current_temp=None if raw_temp == NO_SENSOR_TEMP else raw_temp / 10.0,
            current_humidity=None if raw_humidity < 0 else raw_humidity / 10.0,
            heater=heater_data,
            settings=settings,
        )

    async def send_command(self, command: Command, value: int) -> None:
        """Send a command (GET /interface.cgi?act=<id>&val=<int>).

        Booleans are sent as 0/1.
        """
        await self._request(f"/interface.cgi?act={int(command)}&val={int(value)}")

    async def set_temperature(self, temperature: float) -> None:
        """Set the target temperature in Celsius.

        Docs: "Celsius to API value: val = Math.round(C * 10)". JavaScript's
        Math.round rounds halves up, unlike Python's round().
        """
        await self.send_command(
            Command.TARGET_TEMPERATURE, math.floor(temperature * 10 + 0.5)
        )
