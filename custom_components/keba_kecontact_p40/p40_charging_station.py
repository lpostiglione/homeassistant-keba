"""P40/P40 Pro charging station wrapper for Home Assistant integration."""

from __future__ import annotations

import asyncio
import dataclasses
import math
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from keba_kecontact_p40 import (
    DeviceInfo,
    KebaP40AuthError,
    KebaP40Client,
    KebaP40Error,
    Meter,
    Session,
    Wallbox,
)

from .const import DOMAIN, MIN_CURRENT

_LOGGER = logging.getLogger(__name__)

# The wallbox logs every REST request in full (restapi + CPM) on a small log partition; when that
# partition fills up the data endpoints start returning 500 until a reboot. So: poll as slowly as
# the official app (15 s), fetch sessions/lmgmt only when they can have changed, back off on errors.
POLL_INTERVAL = 15  # seconds
MAX_BACKOFF = 300  # seconds
SLOW_REFRESH = 600  # seconds, safety refresh of sessions + load management config
SLOW_RETRY = 60  # seconds, when the load management config could not be read
UPDATE_FIRST_CHECK = 60  # seconds after setup until the first update check
UPDATE_CHECK = 86400  # seconds between update checks: the wallbox asks KEBA's portal
UPDATE_RETRY = 3600  # seconds, when a check failed
UPDATE_WATCH = 3600  # seconds an update we requested is followed (KEBA: up to 60 minutes)
UPDATE_GRACE = 60  # seconds after a request in which it may still report the update before
UPDATING = {  # the states of an update that is under way
    "DOWNLOAD_SCHEDULED", "DOWNLOADING", "DOWNLOADED", "SIGNATURE_VERIFIED", "INSTALL_SCHEDULED",
    "INSTALLING",
}
# BLOCKED is an open session whose car is not drawing power (full, paused): still authorized
ACTIVE_SESSION_STATES = ("INITIATED", "PWM_CHARGING", "BLOCKED")
SESSION_LOOKUPS = 3  # polls to look for a session the wallbox reports but does not list yet


def _scaled(value: float | None, divisor: int) -> float | None:
    """A raw wallbox value in its entity's unit. The wallbox sends null for what it cannot read."""
    return None if value is None else value / divisor


def _flag(value: bool | None, on: int = 1, off: int = 0) -> int | None:
    """A wallbox flag as its entity's number. One the wallbox leaves out stays unknown."""
    return None if value is None else on if value else off


# The wallbox's error code, as KEBA documents it for Modbus register 1006 (Modbus TCP
# Programmers Guide V1.04) and as the KEBA app reads it from the REST API: a decimal number
# laid out as location | severity | 00 | specific code (hex digits 8 | 7 | 6-5 | 4-1).
ERROR_LOCATIONS = {1: "base I/O", 2: "metering", 3: "safety"}
ERROR_SEVERITIES = {  # with KEBA's remedy
    1: ("normal", "Unplug the cable"),
    2: ("system", "Restart the wallbox"),
    3: ("critical", "Contact support"),
}
ERROR_NAMES = {  # by (location, specific code)
    (1, 1): "Internal error",
    (1, 2): "Overcurrent",
    (1, 3): "Connector lock failure",
    (1, 4): "High temperature",
    (1, 5): "Power meter frozen",
    (1, 6): "Session inconsistency",
    (2, 1): "Internal error",
    (2, 2): "Power meter failure",
    (3, 1): "Internal error",
    (3, 2): "Ground failure",
    (3, 3): "Power switch failure",
    (3, 4): "High temperature",
    (3, 5): "EV communication error",
}
# DEGRADED is, in KEBA's API description, "The wallbox has some error (see the errorCode)"
# Why the wallbox says a session ended (its terminationReason), in plain words
END_REASONS = {
    "UNPLUG_EV": "Car unplugged",
    "SOCKET_FAILURE": "Wallbox fault",
    "LOCAL": "Closed by the wallbox",
    "REMOTE": "Stopped remotely",
    "SOCKET_FW_UPDATE": "Firmware update",
    "SOCKET_HEARTBEAT_TIMEOUT": "Heartbeat timeout",
    "SOCKET_REBOOT": "Wallbox restart",
    "POWER_LOSS": "Power loss",
    "HARD_RESET": "Hard reset",
    "SOFT_RESET": "Soft reset",
    "UNLOCK_CONNECTOR": "Connector unlocked",
    "DE_AUTHORIZED": "Authorization withdrawn",
    "USER_TERMINATED_RFID": "Stopped with an RFID tag",
    "USER_TERMINATED_SMARTHOME": "Stopped by a smart home command",
    "USER_TERMINATED_PAYMENT_TERMINAL": "Stopped at the payment terminal",
    "FORCE_CLOSE": "Closed by force",
}


def end_reason_text(reason: Any) -> str | None:
    """The end reason in plain words; one this list does not know keeps its own words."""
    if not reason or not isinstance(reason, str):
        return None
    return END_REASONS.get(reason) or reason.replace("_", " ").capitalize()


ERROR_STATES = ("RECOVER_FROM_ERROR", "UNRECOVERABLE_ERROR", "DEGRADED")


def decode_error(raw: Any, state: str | None) -> tuple[str, dict[str, Any]]:
    """Name the fault in the wallbox's error code, with where it is and what KEBA advises.

    The wallbox sends no code while it is healthy. A code that does not fit the layout, or
    that KEBA's table does not name, is an unknown error: no meaning is guessed.
    """
    try:
        code = int(str(raw).strip(), 0) if raw not in (None, "") else 0
    except ValueError:
        return "Unknown error", {"code": str(raw)[:20]}
    if code == 0:
        return ("Unknown error" if state in ERROR_STATES else "No error"), {}
    location, severity = code >> 28, code >> 24 & 0xF
    if (
        not 0 < code <= 0xFFFFFFFF
        or location not in ERROR_LOCATIONS
        or severity not in ERROR_SEVERITIES
        or code >> 16 & 0xFF
    ):
        return "Unknown error", {"code": code}
    return ERROR_NAMES.get((location, code & 0xFFFF), "Unknown error"), {
        "code": code,
        "hex": f"0x{code:08X}",
        "location": ERROR_LOCATIONS[location],
        "severity": ERROR_SEVERITIES[severity][0],
        "remedy": ERROR_SEVERITIES[severity][1],
    }


def offered_version(offer: dict | None, installed: str | None) -> str | None:
    """The version an update check offers: the installed one when it offers none, None while
    no check has answered. The portal names the version in the file name only."""
    if offer is None:
        return None
    if not offer:
        return installed
    if offer.get("version"):
        return str(offer["version"])
    name = str(offer["location"]).rsplit("/", 1)[-1]  # KC-P40-SW-V1.6.0_<id>.raucb
    match = re.search(r"V(\d+(?:\.\d+)+)", name)
    return match.group(1) if match else name


def next_poll_delay(delay: float, ok: bool) -> float:
    """Base interval after a successful poll, exponential backoff after a failed one."""
    return POLL_INTERVAL if ok else min(delay * 2, MAX_BACKOFF)


def split_sessions(sessions: list[Session]) -> tuple[Session | None, Session | None]:
    """Return (active session, most recent closed session) from a newest-first session list."""
    active = next((s for s in sessions if s.status in ACTIVE_SESSION_STATES), None)
    closed = next(
        (s for s in sessions if s.end_date_ms is not None and s.status == "CLOSED"), None
    )
    return active, closed


class P40ChargingStation:
    """A P40/P40 Pro charging station: polls it and exposes its state under the entity keys."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        api_client: KebaP40Client,
        serial_number: str,
    ) -> None:
        """Initialize the P40 charging station."""
        self._api = api_client
        self._serial_number = serial_number
        self._device_info: DeviceInfo | None = None
        self._state_cache: dict[str, Any] = {}
        self._listener_unsubs: dict = {}
        self._force_refresh = False
        self._update_lock = asyncio.Lock()
        self.coordinator = DataUpdateCoordinator(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"KEBA P40 {serial_number}",
            update_method=self._async_update_data,
            update_interval=timedelta(seconds=POLL_INTERVAL),
        )
        self._current_session: Session | None = None
        self._last_completed_session: Session | None = None
        self._max_available_current: int | None = None  # in mA, from load management config
        self._nominal_voltage: int | None = None  # in V, from load management config
        self._last_state_key: tuple | None = None  # state when sessions were last fetched
        self._session_lookups = 0  # polls in a row that found no session for an active wallbox
        # A session was open since the last closed one we know was listed: until a newer closed
        # one is, how "the last session" ended is not known (see the end details below)
        self._end_unconfirmed = False
        self._next_slow_refresh = 0.0  # monotonic time of the next sessions + lmgmt refresh
        # The update check makes the wallbox ask KEBA's portal: not in the poll that sets up
        self._next_update_check = time.monotonic() + UPDATE_FIRST_CHECK
        self._language = hass.config.language if hass.config.language in ("fr", "de") else "en"
        self._package_version: str | None = None
        # When the versions are read next (monotonic): at the start and after a failed poll,
        # as a restart may have changed them; math.inf while they are known
        self._versions_due = 0.0
        self._update_offer: dict | None = None  # {} = the portal offers none, None = not known
        self._update_status: str | None = None  # of an update we requested, while we watch it
        self._update_percent: int | None = None
        self._update_watch_until = 0.0  # monotonic; 0 = no update of ours to watch
        self._install_lock = asyncio.Lock()  # a second install finds the first one's watch
        # Set by the Firmware entity while it is enabled: without it the wallbox is never
        # asked to contact KEBA's portal
        self.check_updates = False

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information."""
        return self._device_info

    async def initialize(self, device_info: DeviceInfo | None = None) -> None:
        """Initialize the charging station."""
        self._device_info = device_info or await self._api.get_device_info()
        self._force_refresh = True
        # Raises ConfigEntryNotReady if the wallbox doesn't answer; the coordinator then polls.
        await self.coordinator.async_config_entry_first_refresh()

    async def _async_update_data(self) -> dict[str, Any]:
        """Coordinator update: poll the wallbox, back off while it fails."""
        ok, reason = False, ""
        try:
            await self._update_state()
            ok = True
        except KebaP40AuthError as err:
            # Asks for the new password; the coordinator stops polling until it is entered.
            # No poll follows that could tell the entities, and after failed polls they are
            # not told of one more: an update shown in progress through a restart ends here.
            self._end_watch()
            self.coordinator.async_update_listeners()
            raise ConfigEntryAuthFailed(str(err)) from err
        except Exception as err:  # noqa: BLE001 - any failure must still feed the backoff
            reason = repr(err)
        delay = next_poll_delay(self.coordinator.update_interval.total_seconds(), ok)
        if self.update_running:  # it restarts: see it come back without the backoff's wait
            delay = POLL_INTERVAL
        elif not ok and self._update_watch_until:
            # The watch ran out while the wallbox is away: from here it is just away. The
            # entities hear of failed polls only once, so the update entity is told now.
            self._end_watch()
            self.coordinator.async_update_listeners()
        self.coordinator.update_interval = timedelta(seconds=delay)
        if not ok:
            raise UpdateFailed(f"{reason}; next try in {delay:.0f} s")
        return self._state_cache

    async def _refresh(self, force: bool = False) -> None:
        """Refresh now (after our own actions), notifying entities via the coordinator."""
        self._force_refresh |= force
        await self.coordinator.async_refresh()

    async def _update_state(self) -> None:
        """Update the state cache from the API. Raises if the wallbox didn't answer."""
        async with self._update_lock:
            await self._update_state_locked()

    async def _quiet(self, request) -> Any:
        """What a request answers; None when it fails, which the caller goes on without.
        A rejected password is not quiet: it has to be asked for."""
        try:
            return await request
        except KebaP40AuthError:
            raise
        except KebaP40Error as err:
            # The library's errors name the request and how it failed, never its answer
            _LOGGER.debug("%s", err)
            return None

    async def _offer(self) -> dict:
        """What KEBA's portal offers; {} when that is nothing newer."""
        return await self._api.check_update(self._language) or {}

    async def _wallbox(self) -> Wallbox:
        """The wallbox's record. One that names no state is not an answer to go by: not
        to show, and not to tell from it that no session is open."""
        wallbox = await self._api.get_wallbox(self._serial_number)
        if wallbox.raw_state is None:
            raise KebaP40Error("The wallbox names no state")
        return wallbox

    async def _update_state_locked(self) -> None:
        try:
            state = await self._wallbox()
        except KebaP40Error:
            self._last_state_key = None  # what it missed meanwhile: read the sessions again
            self._versions_due = 0.0
            raise
        if (now := time.monotonic()) >= self._versions_due:
            # it may be back from an update made in the KEBA app
            package = await self._quiet(self._api.package_version())
            rest_api = await self._api.api_version()
            self._set_package(package)
            if rest_api and self._device_info:
                self._device_info = dataclasses.replace(self._device_info, api_version=rest_api)
            # No answer: again in an hour, not with every poll (the wallbox logs each request)
            self._versions_due = math.inf if package and rest_api else now + UPDATE_RETRY
        # A forced refresh (after our own actions) also re-reads sessions and the load management
        # config. It waits for a poll the wallbox answers, so a failed one cannot swallow it.
        force, self._force_refresh = self._force_refresh, False

        now = time.monotonic()
        slow_due = force or now >= self._next_slow_refresh
        if slow_due:
            # mA. Unknown when the read fails (a limit set just before must not show the old
            # value), and then read again soon.
            config = await self._quiet(self._api.get_load_management())  # one request for both
            self._max_available_current = config and config.max_available_current_ma
            self._nominal_voltage = config and config.nominal_voltage_v
            self._next_slow_refresh = now + (
                SLOW_RETRY if self._max_available_current is None else SLOW_REFRESH
            )
        if not state.session_active:
            self._session_lookups = 0
        if self._update_watch_until:
            await self._watch_update(now)
        if self.check_updates and now >= self._next_update_check:
            await self._check_update(now)

        state_key = (state.raw_state, state.session_active, state.vehicle_plugged)
        if slow_due or state_key != self._last_state_key:
            sessions = await self._quiet(self._api.get_sessions(self._serial_number, limit=5))
            if sessions is None:
                # The request failed: keep the sessions we know and ask again soon
                self._next_slow_refresh = min(self._next_slow_refresh, now + SLOW_RETRY)
                self._last_state_key = state_key
            else:
                self._current_session, last_closed = split_sessions(sessions)
                if last_closed:
                    if last_closed.id != getattr(self._last_completed_session, "id", None):
                        self._end_unconfirmed = False  # a newer one: the end is known again
                    self._last_completed_session = last_closed
                # A just-started session may not be in the session list yet: look again on the
                # next polls, whatever the state then (it may have ended meanwhile), but not
                # forever (every request is logged on the wallbox, see above)
                missing = state.session_active and not self._current_session
                self._session_lookups = self._session_lookups + 1 if missing else 0
                done = not missing or self._session_lookups >= SESSION_LOOKUPS
                self._last_state_key = state_key if done else None
            # Session IDs only: the sessions carry the RFID tokens
            _LOGGER.debug(
                "Sessions for %s: current=%s, last completed=%s",
                self._serial_number,
                self._current_session and self._current_session.id,
                self._last_completed_session and self._last_completed_session.id,
            )

        # Map P40 state to the format expected by entities
        # This mapping ensures compatibility with existing entity code
        
        # Basic state
        self._state_cache["State"] = self._map_state(state.raw_state)
        self._state_cache["State_details"] = self._map_state_details(state.raw_state)
        self._state_cache["Plug"] = _flag(state.vehicle_plugged, on=7)
        
        # The limit the number entity sets: the installation's maximum available current (load
        # management). Unknown until read; the current offered right now is "Curr offered".
        self._state_cache["Curr user"] = _scaled(self._max_available_current, 1000)
        # The same limit as a power, reckoned as the KEBA app does: per ampere, the nominal
        # voltage on each phase in use (before a car says so: on each the wallbox has).
        used = state.phase_used.split("_") if state.phase_used else []
        phases = len(used) if used and set(used) <= {"L1", "L2", "L3"} else state.max_phases
        per_ampere = self._state_cache["kW per A"] = (
            phases * self._nominal_voltage / 1000 if phases and self._nominal_voltage else None
        )
        self._state_cache["Power limit"] = (
            round(self._max_available_current / 1000 * per_ampere, 1)  # as the app: 0.1 kW
            if per_ampere and self._max_available_current is not None
            else None
        )
        self._state_cache["Package version"] = self._package_version
        self._state_cache["Update version"] = offered_version(
            self._update_offer, self._package_version
        )
        # Home Assistant takes at most 255 characters as the summary of a release
        self._state_cache["Update notes"] = (
            str((self._update_offer or {}).get("description") or "")[:255] or None
        )
        self._state_cache["Update in progress"] = self._update_status in UPDATING
        self._state_cache["Update percent"] = (
            self._update_percent if self._update_status == "DOWNLOADING" else None
        )
        # Out of service is a state of its own; in an error or offline state it is not known
        self._state_cache["In service"] = (
            False
            if state.raw_state == "UNAVAILABLE"
            else True
            if state.raw_state in ("IDLE", "READY_FOR_CHARGING", "CHARGING", "SUSPENDED")
            else None
        )

        # Meter values. No meter in the answer reads like a meter of nulls: unknown, not stale.
        meter = state.meter or Meter(None, None, None, None, None, None, ())
        # meterValue is total energy (like odometer), convert mWh to kWh
        self._state_cache["E total"] = _scaled(meter.energy_mwh, 1000000)
        # Convert mW to kW (sensor expects kW)
        self._state_cache["P"] = _scaled(meter.power_mw, 1000000)
        # Convert mA to A - currentOffered is what's being offered to the vehicle right now
        self._state_cache["Curr offered"] = _scaled(meter.current_offered_ma, 1000)
        # Power factor (cos phi * 1000, convert to decimal)
        self._state_cache["PF"] = _scaled(meter.power_factor, 1000)

        # P40-specific: Temperature in hundredths of degree to degrees
        self._state_cache["Temperature"] = _scaled(meter.temperature_centi_c, 100)

        # P40-specific: Phases supported
        self._state_cache["Phases Supported"] = meter.phases_supported

        # Phase currents and voltages, under the phase the wallbox names for each line; by
        # position only when it names none. A phase that is not in the answer, or that the
        # answer does not tell apart (no name, the same name twice), reads unknown.
        lines = meter.lines[:3]
        names = [line.phase for line in lines]
        if not any(names):
            names = ["L1", "L2", "L3"][: len(lines)]
        for n in "123":
            self._state_cache[f"I{n}"] = self._state_cache[f"U{n}"] = None
        for name, line in zip(names, lines):
            if name in ("L1", "L2", "L3") and names.count(name) == 1:
                self._state_cache[f"I{name[1]}"] = _scaled(line.current_ma, 1000)  # mA to A
                self._state_cache[f"U{name[1]}"] = line.voltage_v

        # Max current and percentage
        self._state_cache["Curr HW"] = self._state_cache["Max curr"] = _scaled(
            state.max_current_ma, 1000
        )  # mA to A
        self._state_cache["Max curr %"] = (
            self._max_available_current / state.max_current_ma * 100
            if state.max_current_ma and self._max_available_current is not None
            else None
        )

        # The switch contacts: inputs X1.1 and X1.2, output X2. The keys are older than these
        # names and stay, because the entities' unique IDs are made from them.
        self._state_cache["Output"] = _flag(state.x11_active)
        self._state_cache["Input"] = _flag(state.x12_active)
        self._state_cache["X2 phaseSwitch"] = _flag(state.x2_active)

        # The "permanently locked" setting of the socket, not whether a cable is locked now
        self._state_cache["Plug_locked"] = state.permanently_locked

        # Binary sensor states
        self._state_cache["State_on"] = state.raw_state == "CHARGING"
        self._state_cache["Plug_EV"] = state.vehicle_plugged
        self._state_cache["AuthON"] = state.authorization_enabled

        # P40-specific: Session active binary sensor
        self._state_cache["Session Active"] = state.session_active

        # Session info
        self._state_cache["Session ID"] = self._current_session.id if self._current_session else None
        self._state_cache["RFID tag"] = self._current_session.token_id if self._current_session else None
        self._state_cache["E start"] = (
            _scaled(self._current_session.starting_meter_value_mwh, 1000000)  # mWh to kWh
            if self._current_session
            else None
        )
        # Convert timestamps from milliseconds to datetime objects (truncate to seconds)
        if self._current_session and self._current_session.start_date_ms:
            self._state_cache["started"] = datetime.fromtimestamp(
                self._current_session.start_date_ms // 1000, tz=timezone.utc
            )
        else:
            self._state_cache["started"] = None
        # How the last session ended. After a session was open and until the wallbox lists
        # it as closed (the list lags, or reading it fails), the last closed one we know is
        # the session before: its end is not this one's. Unknown then. While a session is
        # open, the end shown is that of the one before, as it always was.
        if state.session_active:
            self._end_unconfirmed = True
        behind = self._end_unconfirmed and not state.session_active
        closed = None if behind else self._last_completed_session
        self._state_cache["ended"] = (
            datetime.fromtimestamp(closed.end_date_ms // 1000, tz=timezone.utc)
            if closed and closed.end_date_ms
            else None
        )
        self._state_cache["reason"] = closed.termination_reason if closed else None
        self._state_cache["Session ended by"] = end_reason_text(self._state_cache["reason"])

        # Session energy in kWh. energyConsumed == live meter - session start meter (verified against
        # the wallbox's own logs), so it stays current without polling the sessions endpoint.
        if self._current_session or state.session_active:
            # Unknown without a meter reading or while the session is not listed yet: neither
            # the session record (as old as its last lookup) nor the last session's energy fits
            start = self._current_session and self._current_session.starting_meter_value_mwh
            self._state_cache["E pres"] = (
                (meter.energy_mwh - start) / 1000000
                if self._current_session and None not in (meter.energy_mwh, start)
                else None
            )
        elif self._last_completed_session:
            # Like the P30: the last session's energy stays until the next session starts
            self._state_cache["E pres"] = _scaled(
                self._last_completed_session.energy_consumed_mwh, 1000000
            )
        else:
            self._state_cache["E pres"] = None  # no session known (yet)

        _LOGGER.debug(
            "Session state cache: Session ID=%s, started=%s, ended=%s, reason=%s, E pres=%s",
            self._state_cache.get("Session ID"),
            self._state_cache.get("started"),
            self._state_cache.get("ended"),
            self._state_cache.get("reason"),
            self._state_cache.get("E pres"),
        )

        # Authorization - for P40, use session_active to determine if charging is authorized
        # Authreq=1 means "authorization required" (locked), Authreq=0 means "authorized" (unlocked)
        # So we invert session_active: if session is active, we're authorized (Authreq=0).
        # That holds for a BLOCKED session too (open and authorized, the car draws no power);
        # stopping from outside closes the session (termination reason REMOTE), so it reads locked.
        self._state_cache["Authreq"] = _flag(state.session_active, on=0, off=1)
        # Also store the actual authorization_enabled setting
        self._state_cache["AuthON"] = state.authorization_enabled

        # P40-specific sensors
        # Raw state from API
        self._state_cache["Raw State"] = state.raw_state
        self._state_cache["Error"], self._state_cache["Error details"] = decode_error(
            state.error_code, state.raw_state
        )
        # The firmware of the wallbox's three boards; the software package is the device's
        # firmware version, and the Firmware update entity's
        self._state_cache["Metering firmware"] = state.firmware_version_metering
        self._state_cache["Safety firmware"] = state.firmware_version_safety
        self._state_cache["REST API version"] = (
            self._device_info and self._device_info.api_version
        ) or None
        # Phase used
        self._state_cache["Phase Used"] = state.phase_used
        # Model
        self._state_cache["Model"] = state.model
        # Error code (always set, even if None)
        self._state_cache["Error Code"] = state.error_code
        # Firmware version (always set, even if None)
        self._state_cache["Firmware Version"] = state.firmware_version

    def _map_state(self, p40_state: str) -> int | None:
        """Map P40 state to legacy state codes. None for a state that has none (an error
        state must not read as 0, idle)."""
        state_mapping = {
            "IDLE": 0,
            "READY_FOR_CHARGING": 1,
            "CHARGING": 3,
            "SUSPENDED": 4,
            "RECOVER_FROM_ERROR": 5,
            "UNAVAILABLE": 254,
            "OFFLINE": 254,
        }
        return state_mapping.get(p40_state)

    def _map_state_details(self, p40_state: str) -> str:
        """Map P40 state to human-readable string."""
        state_details = {
            "IDLE": "ready",
            "READY_FOR_CHARGING": "ready",
            "CHARGING": "charging",
            "SUSPENDED": "suspended",
            "RECOVER_FROM_ERROR": "error",
            # not "unavailable": in Home Assistant that means the wallbox cannot be reached
            "UNAVAILABLE": "out of service",
            "OFFLINE": "offline",
            "INSTALLER_MODE": "installer mode",
            "TOKEN_PROGRAMMING_MODE": "token programming",
            "UNRECOVERABLE_ERROR": "error",
            "DEGRADED": "degraded",
        }
        return state_details.get(p40_state, "unknown")

    def get_value(self, key: str) -> Any:
        """Get a cached value."""
        return self._state_cache.get(key)

    def add_callback(self, callback) -> None:
        """Add a callback, called after every coordinator update (success or failure)."""
        self._listener_unsubs[callback] = self.coordinator.async_add_listener(callback)

    def remove_callback(self, callback) -> None:
        """Remove a callback."""
        if unsub := self._listener_unsubs.pop(callback, None):
            unsub()

    async def restart(self) -> None:
        """Reboot the wallbox. Note: when its REST API is already failing this is refused too."""
        if not await self._accepted(self._api.reboot()):
            raise HomeAssistantError("The wallbox did not accept the restart request")

    async def _send(self, request) -> Any:
        """Send a request of the user's. A rejected password asks for the new one, also with
        polling off."""
        try:
            return await request
        except KebaP40AuthError as err:
            self.coordinator.config_entry.async_start_reauth(self.coordinator.hass)
            raise HomeAssistantError(str(err)) from err

    async def _accepted(self, request) -> bool:
        """Send a command. Whether the wallbox took it: not when it refuses, fails or is away."""
        try:
            await self._send(request)
        except KebaP40Error as err:
            _LOGGER.debug("%s", err)
            return False
        return True

    async def _command(self, request, what: str) -> None:
        """Send a command, re-read the wallbox either way, raise if it was not accepted."""
        accepted = await self._accepted(request)
        await self._refresh(force=True)
        if not accepted:
            raise HomeAssistantError(f"The wallbox did not accept the request to {what}")

    async def start(self, rfid: str | None = None) -> None:
        """Start charging."""
        # P40 uses token_id instead of RFID
        token_id = rfid if rfid else None
        await self._command(
            self._api.start_charging(self._serial_number, token_id), "start charging"
        )

    async def stop(self, rfid: str | None = None) -> None:
        """Stop charging."""
        await self._command(self._api.stop_charging(self._serial_number), "stop charging")

    async def unlock_socket(self) -> None:
        """Unlock the charging socket."""
        await self._command(self._api.unlock(self._serial_number), "unlock the socket")

    async def request_data(self) -> None:
        """Request updated data from the charging station."""
        await self._refresh(force=True)
        if not self.coordinator.last_update_success:
            raise HomeAssistantError("The wallbox did not answer")

    async def set_current_max_permanent(self, current: float) -> None:
        """Set maximum available current permanently."""
        # Convert A to mA
        current_ma = int(current * 1000)
        await self._command(
            self._api.set_load_management({"max_available_current": current_ma}),
            f"set the current to {current:g} A",
        )

    async def set_power_max_permanent(self, power: float) -> None:
        """Set the same limit from a power in kW: the most whole amperes that stay within it.

        The power is shown to 0.1 kW. Amperes stay within a power when their own power
        does, or when what is shown for them does: the 11.0 shown for 16 A (11.04 kW)
        comes back as 16 A, and 3.4 kW on one phase sets 14 A, not the 15 A (3.45 kW)
        that would show as 3.5.
        """
        per_ampere = self._state_cache.get("kW per A")
        if not per_ampere:
            raise HomeAssistantError("The wallbox has not reported its voltage and phases yet")
        # shortcut: whole amperes, like the current number; a fraction was never tried on a
        # wallbox. The most amperes that can show as this power, then one less if they don't.
        amperes = math.floor((power + 0.05) / per_ampere + 1e-6)
        exact = amperes * per_ampere
        if min(exact, round(exact, 1)) > power + 1e-9:
            amperes -= 1
        # The range starts a little below what 6 A show (its bounds are tenths): that is 6 A
        await self.set_current_max_permanent(max(amperes, MIN_CURRENT))

    async def _check_update(self, now: float) -> None:
        """Read the installed package and have the wallbox ask KEBA's portal what is newer.

        A check that fails keeps what the last one found and is tried again sooner.
        """
        status = await self._quiet(self._api.update_status()) or {}
        if not self._update_watch_until and status.get("updateProcessStatus") in UPDATING:
            # Started before Home Assistant restarted, or in the KEBA app: follow it too
            self._update_watch_until = now + UPDATE_WATCH
            self._update_status = status["updateProcessStatus"]
            self._update_percent = status.get("firmwareDownloadPercent")
        version = await self._quiet(self._api.package_version())
        if not self.check_updates:  # disabled while we read: the portal is not asked
            return
        offer = await self._quiet(self._offer())
        self._set_package(version)
        if offer is not None:
            self._update_offer = offer
        failed = version is None or offer is None
        self._next_update_check = now + (UPDATE_RETRY if failed else UPDATE_CHECK)

    @property
    def package_version(self) -> str | None:
        """The installed software package: the firmware version of the device."""
        return self._package_version

    def _set_package(self, version: str | None) -> None:
        """Keep a version that was read, and show a new one on the device as its firmware."""
        if not version or version == self._package_version:
            return
        self._package_version = version
        self._versions_due = 0.0  # another package may bring another REST API: next poll
        registry = dr.async_get(self.coordinator.hass)
        ours = (DOMAIN, self._device_info.serial_number) if self._device_info else None
        for device in dr.async_entries_for_config_entry(
            registry, self.coordinator.config_entry.entry_id
        ):
            if ours in device.identifiers:
                registry.async_update_device(device.id, sw_version=version)

    @property
    def update_running(self) -> bool:
        """An update we follow is under way, which includes the wallbox's restart. Not for
        longer than the watch lasts: a wallbox that stays away is then just away."""
        return time.monotonic() < self._update_watch_until

    async def _watch_update(self, now: float) -> None:
        """Follow the update we requested until it ends; then read the version again."""
        status = await self._quiet(self._api.update_status()) or {}
        was_running = self._update_status in UPDATING
        answered = bool(status.get("updateProcessStatus"))
        if answered:
            self._update_status = status["updateProcessStatus"]
            self._update_percent = status.get("firmwareDownloadPercent")
        # Right after the request it may still report the update before. After that, or after
        # a running status, any other status is how ours ended, also when the restart or
        # failed polls hid the steps between. Only a status read now counts, not a kept one.
        settled = was_running or now >= self._update_watch_until - UPDATE_WATCH + UPDATE_GRACE
        ended = answered and settled and self._update_status not in UPDATING
        if ended and self._update_status != "INSTALLED":
            _LOGGER.warning("The wallbox's update ended as %s", self._update_status)
        if ended or now >= self._update_watch_until:
            self._end_watch()

    def _end_watch(self) -> None:
        """Stop following the update; the next poll that answers reads the version it runs."""
        self._update_watch_until = 0.0
        self._update_status = self._update_percent = None
        self._next_update_check = 0.0

    async def install_update(self) -> None:
        """Have the wallbox download and install the update KEBA's portal offers. It reboots."""
        async with self._install_lock:
            if self._update_watch_until:
                raise HomeAssistantError("The wallbox is already installing an update")
            # Also asked of the wallbox: an update started before Home Assistant restarted,
            # or in the KEBA app, may be one we do not follow yet
            status = await self._send(self._quiet(self._api.update_status()))
            if status is None:
                raise HomeAssistantError("The wallbox did not say whether it is installing an update")
            if status.get("updateProcessStatus") in UPDATING:
                raise HomeAssistantError("The wallbox is already installing an update")
            # Asked again now: the wallbox forgets its last check when it restarts
            offer = await self._send(self._quiet(self._offer()))
            if offer is not None:
                self._update_offer = offer
            if not offer:
                await self._refresh()  # an offer that was withdrawn is no longer shown
                raise HomeAssistantError(
                    "KEBA's portal offers no update"
                    if offer == {}
                    else "The wallbox could not ask KEBA's portal for the update"
                )
            # Asked last, right before the request, and not taken from the last poll: only an
            # explicit "no session" will do
            state = await self._send(self._quiet(self._wallbox()))
            # Only a plain "no" lets the update through: anything else the wallbox sends
            # in that field, or no answer, is not one
            if state is None or not isinstance(state.session_active, bool):
                raise HomeAssistantError(
                    "The wallbox did not say whether a charging session is open"
                )
            if state.session_active:
                raise HomeAssistantError(
                    "A charging session is open, and the update restarts the wallbox"
                )
            accepted = await self._accepted(self._api.request_update(offer))
            if accepted:
                self._update_watch_until = time.monotonic() + UPDATE_WATCH
            await self._refresh(force=True)
            if not accepted:
                raise HomeAssistantError(
                    "The wallbox did not accept the request to install the update"
                )

    async def set_in_service(self, available: bool) -> None:
        """Put the wallbox in service, or out of it until it is put back."""
        await self._command(
            self._api.set_availability(self._serial_number, available),
            "put the wallbox in service" if available else "take the wallbox out of service",
        )

    async def close(self) -> None:
        """Stop polling."""
        await self.coordinator.async_shutdown()

