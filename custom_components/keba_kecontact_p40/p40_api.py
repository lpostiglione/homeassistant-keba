"""REST API client for KEBA P40/P40 Pro charging stations."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import logging
import re
from typing import Any

import aiohttp

from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.ssl import get_default_no_verify_context

_LOGGER = logging.getLogger(__name__)

# API timeout in seconds. The wallbox's own CPM timeout is 60 s and the official app waits 120 s;
# aborting early just makes the single-worker REST server do the work twice.
API_TIMEOUT = 30
UPDATE_REQUEST_KEYS = (
    "location", "checkDate", "retries", "retryInterval", "description", "signingCertificate",
    "signature",
)


class P40AuthError(HomeAssistantError):
    """The wallbox rejected the password."""


@dataclass
class P40DeviceInfo:
    """Device information for P40/P40 Pro charging station."""

    device_id: str
    manufacturer: str = "KEBA"
    model: str = ""  # the product key, e.g. KC-P40-16EU0-C6S1AM00-LS1R1101BL0-BK00
    sw_version: str = ""  # of the REST API
    webconfigurl: str = ""
    hw_version: str | None = None  # the product's revision
    mac_addresses: tuple[str, ...] = ()  # of its network interfaces

    @property
    def model_name(self) -> str:
        """The model as KEBA's catalogue describes it, e.g.
        "KeContact P40 Black (11kW-3phase | cable 6m | BLE-WLAN | RFID | MID)".

        Read from the product key by the table in KEBA's technical data, checked against
        the keys and descriptions in KEBA's product overviews. A part the key does not give
        is left out; a key of another family stays as it is.
        """
        blocks = self.model.split("-")
        if len(blocks) < 4 or blocks[:2] != ["KC", "P40"]:
            return self.model
        # Each character is one position of KEBA's table: "C6S1AM00" is connector, cable,
        # phases, maximum current, RCD, meter, PLC; "LS1R1101BL0" is LAN, serial, I/O, RFID,
        # Bluetooth, WLAN, LTE, ...; "BK00" is the cover's colour and the customer's options
        amperes = (re.match(r"(16|32)\D", blocks[2]) or [None, None])[1]
        body, radio, cover = (block.ljust(11) for block in (blocks + ["", ""])[3:6])
        phases = {"1": "1", "3": "3", "S": "3"}.get(body[2])  # S: three, switchable to one
        power = {("16", "1"): "3.7", ("16", "3"): "11", ("32", "1"): "7.4", ("32", "3"): "22"}.get(
            (amperes, phases)
        )
        plc = body[6] == "P"
        name = [
            # a 16 A wallbox with the PLC module is sold as a P40, a 32 A one without it too
            "KeContact P40 Pro" if amperes == "32" and plc else "KeContact P40",
            {"WH": "White", "BK": "Black"}.get(cover[:2]),
            "Dienstwagen" if cover[2:4] == "CC" else None,  # the company car edition
        ]
        features = [
            power and f"{power}kW-{phases}phase",
            f"cable {body[1]}m" if body[0] in "CPT" and body[1] in "46"
            else "cable" if body[0] in "CPTN"
            else "socket" if body[0] in "SR"
            else None,
            "-".join(
                word for word, at in (("BLE", 4), ("WLAN", 5), ("LTE", 6)) if radio[at] == "1"
            ),
            ("RFID-15118" if plc else "RFID") if radio[3] == "R" else None,
            {"M": "MID", "L": "MessEV"}.get(body[5]),  # the uncalibrated one is not named
        ]
        features = " | ".join(filter(None, features))
        return " ".join(filter(None, name)) + (f" ({features})" if features else "")


def config_value(answer: Any, key: str) -> str | None:
    """One value of a config answer, {"configs": [{"key": ..., "value": ...}]}, as text."""
    pairs = answer.get("configs") if isinstance(answer, dict) else None
    value = next(
        (
            pair.get("value")
            for pair in (pairs if isinstance(pairs, list) else [])
            if isinstance(pair, dict) and pair.get("key") == key
        ),
        None,
    )
    return value.strip() if isinstance(value, str) and value.strip() else None


def network_macs(answer: Any) -> tuple[str, ...]:
    """The MAC addresses of the wallbox's network interfaces, in use or not: each is its
    own, whichever it is reached by. From its answer {"data": [{"macAddr": ...}, ...]};
    the loopback has none (all zeros)."""
    interfaces = answer.get("data") if isinstance(answer, dict) else None
    macs = (
        interface.get("macAddr")
        for interface in (interfaces if isinstance(interfaces, list) else [])
        if isinstance(interface, dict)
    )
    return tuple(
        mac.lower()
        for mac in macs
        if isinstance(mac, str)
        and re.fullmatch(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", mac)
        and mac != "00:00:00:00:00:00"
    )


@dataclass
class P40MeterInfo:
    """Meter information from P40 charging station."""

    # None: the wallbox left the reading out
    meter_value: int | None  # mWh
    total_active_power: int | None  # mW
    total_power_factor: int | None  # cos phi * 10^3
    phases_supported: int | None
    current_offered: int | None  # mA
    temperature: int | None  # hundredths of degree Celsius
    lines: list[dict[str, Any]]


@dataclass
class P40WallboxState:
    """State information for P40 wallbox."""

    number: int
    serial_number: str
    state: str
    # The flags are optional in the wallbox's API: None when it leaves one out
    vehicle_plugged: bool | None
    authorization_enabled: bool | None
    session_active: bool | None
    meter: P40MeterInfo | None
    max_phases: int | None
    max_current: int | None  # mA
    phase_used: str | None
    ip_address: str
    model: str | None
    firmware_version: str | None
    error_code: str | None
    alias: str | None
    x2active: bool | None = None
    x11active: bool | None = None
    x12active: bool | None = None
    permanently_locked: bool | None = None
    firmware_version_metering: str | None = None
    firmware_version_safety: str | None = None


@dataclass
class P40SessionInfo:
    """Session information from P40 charging station."""

    id: int | None  # sessionSequenceId
    wallbox_number: int
    wallbox_serial_number: str
    wallbox_alias: str | None
    status: str
    starting_meter_value: int | None  # mWh
    start_date: int  # unix timestamp
    energy_consumed: int | None  # mWh
    energy_consumed_in_kwh: float | None  # kWh
    duration: int | None  # milliseconds
    token_id: str | None  # RFID token
    ending_meter_value: int | None  # mWh
    end_date: int | None  # unix timestamp
    termination_reason: str | None
    transaction_token: str | None


class P40CertificateError(P40AuthError):
    """The wallbox shows another certificate than the one it was set up with."""


async def certificate_fingerprint(host: str) -> str:
    """SHA-256, as hex, of the certificate the host shows now. Sends nothing to it."""
    async with asyncio.timeout(API_TIMEOUT):
        _, writer = await asyncio.open_connection(
            host, 8443, ssl=get_default_no_verify_context()
        )
    try:
        certificate = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
        return hashlib.sha256(certificate).hexdigest()
    finally:
        writer.close()


class P40ApiClient:
    """REST API client for KEBA P40/P40 Pro charging stations."""

    def __init__(
        self, host: str, session: aiohttp.ClientSession, fingerprint: str | None = None
    ) -> None:
        """Initialize the P40 API client. The session is the caller's, and stays open.

        With a fingerprint, no request goes to a host that shows another certificate.
        """
        self._host = host
        self._session = session
        # False: the certificate is self-signed, so only the fingerprint can check it. No
        # request follows a redirect: it could lead to plain HTTP, where nothing is checked.
        self._ssl: aiohttp.Fingerprint | bool = (
            aiohttp.Fingerprint(bytes.fromhex(fingerprint)) if fingerprint else False
        )
        self._base_url = f"https://{host}:8443"
        self._access_token: str | None = None
        self._refresh_token: str | None = None
        # Store credentials for re-authentication
        self._username: str | None = None
        self._password: str | None = None
        self._refresh_lock = asyncio.Lock()
        self._serial: str | None = None  # as /serialnumber reported it

    async def close(self) -> None:
        """Log out (revoke our tokens on the wallbox)."""
        await self.logout()

    async def is_p40(self) -> bool:
        """Whether the host answers like a P40. Asked before any password is sent to it.

        True if it reports a serial number or a REST API version without a login, as a
        P40 does. Firmware 2.4.0 can answer /serialnumber with HTTP 500, hence both.
        """
        if re.fullmatch(r"\d{6,}", await self.reported_serial() or ""):
            return True
        try:
            async with asyncio.timeout(API_TIMEOUT):
                async with self._session.get(
                    f"{self._base_url}/version", ssl=self._ssl, allow_redirects=False
                ) as response:
                    return response.status == 200 and bool(
                        re.fullmatch(r'"?\d+\.\d+\.\d+[\w.+-]*"?', (await response.text()).strip())
                    )
        except aiohttp.ServerFingerprintMismatch as err:
            raise P40CertificateError(f"The P40 at {self._host} shows another certificate") from err

    async def login(self, username: str = "admin", password: str = "") -> bool:
        """Log in to the wallbox.

        False when it cannot be reached or answers with an error (tried again later).
        Raises P40AuthError when it rejects the password.
        """
        _LOGGER.debug("Logging in to the P40 at %s", self._host)
        # Store credentials for token refresh/re-authentication
        self._username = username
        self._password = password

        session = self._session
        url = f"{self._base_url}/v2/jwt/login"

        try:
            async with asyncio.timeout(API_TIMEOUT):
                async with session.post(
                    url,
                    json={"username": username, "password": password},
                    ssl=self._ssl, allow_redirects=False,
                ) as response:
                    status = response.status
                    if status == 200:
                        data = await response.json()
                        tokens = data if isinstance(data, dict) else {}
                        # A 200 without a token is no login. The token in use stays: without
                        # one no request is sent, and so none would ever log in again.
                        if tokens.get("accessToken"):
                            self._access_token = tokens["accessToken"]
                            self._refresh_token = tokens.get("refreshToken")
                            return True
        except (asyncio.TimeoutError, aiohttp.ClientError, ValueError) as err:
            # Only its type: an answer that cannot be decoded carries the tokens in the error
            _LOGGER.warning("Login to the P40 at %s failed: %s", self._host, type(err).__name__)
            return False
        # 401 is the wallbox's documented answer to a wrong password. Anything else (the nginx
        # rate limit 503, a 5xx) can pass by itself.
        if status == 401:
            raise P40AuthError(f"The P40 at {self._host} rejected the password")
        _LOGGER.warning("Login to the P40 at %s failed with status %s", self._host, status)
        return False

    async def logout(self) -> None:
        """Revoke our access + refresh token on the wallbox, like the official app does."""
        if not self._refresh_token:
            return
        try:
            async with asyncio.timeout(10):
                await self._request("POST", "/v2/jwt/logout", {"refreshToken": self._refresh_token})
        except (asyncio.TimeoutError, P40AuthError) as err:
            _LOGGER.debug("Logout from P40 at %s failed: %r", self._host, err)
        self._access_token = self._refresh_token = None

    async def _relogin(self) -> bool:
        """Full login with the stored credentials (only when the refresh token is rejected)."""
        if self._username is None:
            return False
        return await self.login(self._username, self._password or "")

    async def _refresh_access_token(self, stale_token: str | None) -> bool:
        """Get a new access token from the refresh token.

        Mirrors the official app: one refresh at a time, keep the refresh token, and log in
        again only when the refresh token itself is rejected. Anything else (nginx rate limit
        503, timeouts, 5xx) is retried on the next poll instead of minting new tokens.
        """
        async with self._refresh_lock:
            if self._access_token != stale_token:
                return True  # another request refreshed while we waited
            if not self._refresh_token:
                return await self._relogin()
            session = self._session
            try:
                async with asyncio.timeout(API_TIMEOUT):
                    async with session.post(
                        f"{self._base_url}/v2/jwt/refresh",
                        headers={"Authorization": f"Bearer {self._refresh_token}"},
                        ssl=self._ssl, allow_redirects=False,
                    ) as response:
                        status = response.status
                        if status == 200:
                            data = await response.json()
                            token = data.get("accessToken") if isinstance(data, dict) else None
                            if token:  # else the old one stays, see login()
                                self._access_token = token
                            return bool(token)
            except (asyncio.TimeoutError, aiohttp.ClientError, ValueError) as err:
                _LOGGER.warning("Token refresh failed (%s), retrying on next poll", err)
                return False
            if status in (401, 422):
                _LOGGER.debug("Refresh token rejected (%s), logging in again", status)
                return await self._relogin()
            _LOGGER.warning("Token refresh returned %s, retrying on next poll", status)
            return False

    async def _request(
        self, method: str, path: str, json_data: dict | None = None, params: dict | None = None,
        _retry_on_401: bool = True, on_204: dict | None = None
    ) -> dict | None:
        """Make an authenticated request to the API.

        Args:
            method: HTTP method (GET, POST, etc.)
            path: API path
            json_data: Optional JSON body data
            params: Optional query parameters
            _retry_on_401: Internal flag to prevent infinite retry loops
        """
        _LOGGER.debug("_request called: method=%s, path=%s, has_json_data=%s, has_params=%s",
                     method, path, json_data is not None, params is not None)

        if not self._access_token:
            _LOGGER.debug("Not logged in, no request to %s", path)
            return None

        _LOGGER.debug("Access token present, making request to %s", path)
        session = self._session
        url = f"{self._base_url}{path}"
        token = self._access_token
        headers = {"Authorization": f"Bearer {token}"}

        try:
            async with asyncio.timeout(API_TIMEOUT):
                # No query values here: start-charging carries the RFID token in one
                _LOGGER.debug("Sending %s request to %s", method, url)
                async with session.request(
                    method, url, json=json_data, headers=headers, ssl=self._ssl, allow_redirects=False, params=params
                ) as response:
                    _LOGGER.debug("Response from %s: status=%s", path, response.status)
                    # 202: the vendor's API description lists it next to 200 for a wallbox read
                    if response.status in (200, 201, 202):
                        # Not logged: session answers carry the RFID tokens
                        return await response.json()
                    elif response.status == 204:  # no content, e.g. "no update"
                        return on_204
                    elif response.status == 401 and _retry_on_401:
                        # Token expired, try to refresh
                        # Normal: the access token lives 15 minutes.
                        _LOGGER.debug("Request to %s got 401, refreshing the token", path)
                        if await self._refresh_access_token(token):
                            # Retry the request with the new token (but don't retry again on 401)
                            return await self._request(
                                method, path, json_data, params, _retry_on_401=False, on_204=on_204
                            )
                        else:
                            _LOGGER.debug("Token refresh failed, no answer for %s", path)
                            return None
                    else:
                        # Debug, like the errors below: the coordinator reports a failed poll
                        # once, and a failed command raises. The answer itself is not logged.
                        _LOGGER.debug(
                            "Request to %s failed with status %s", path, response.status
                        )
                        return None
        except aiohttp.ServerFingerprintMismatch as err:  # while polling: asks the user
            raise P40CertificateError(f"The P40 at {self._host} shows another certificate") from err
        # ValueError: an answer that is no JSON
        except (asyncio.TimeoutError, aiohttp.ClientError, ValueError) as err:
            # aiohttp errors quote the whole URL, and a query can carry the RFID token
            _LOGGER.debug("Error during request to %s: %s (type: %s)",
                         path, "details withheld" if params else err, type(err).__name__)
            return None

    async def reported_serial(self) -> str | None:
        """The serial number the host reports without a login, asked once.

        None when it reports none: firmware 2.4.0 (PKG-1.4.0) can answer with HTTP 500. The
        wallbox list, which needs the login, names it then.
        """
        if self._serial:  # one answer for every check made with it
            return self._serial
        try:
            async with asyncio.timeout(API_TIMEOUT):
                async with self._session.get(
                    f"{self._base_url}/serialnumber", ssl=self._ssl, allow_redirects=False
                ) as response:
                    if response.status == 200:
                        # Plain digits, or the same as a JSON string: one form for both
                        self._serial = (await response.text()).strip().strip('"') or None
                        return self._serial
                    _LOGGER.debug("Request to /serialnumber failed with status %s", response.status)
        except aiohttp.ServerFingerprintMismatch as err:
            raise P40CertificateError(f"The P40 at {self._host} shows another certificate") from err
        except (asyncio.TimeoutError, aiohttp.ClientError) as err:
            _LOGGER.warning("Error during request to /serialnumber: %s", err)
        return None

    async def api_version(self) -> str:
        """The version of the REST API, e.g. "2.5.1"; "" when the wallbox does not say."""
        version = ""
        try:
            async with asyncio.timeout(API_TIMEOUT):
                async with self._session.get(
                    f"{self._base_url}/version", ssl=self._ssl, allow_redirects=False
                ) as response:
                    if response.status == 200:
                        version = await response.json()  # a JSON string
                    else:
                        _LOGGER.warning(
                            "Request to /version failed with status %s", response.status
                        )
        except (asyncio.TimeoutError, aiohttp.ClientError, ValueError) as err:
            _LOGGER.warning("Error during request to /version: %s", err)
        return version if isinstance(version, str) else ""

    async def get_device_info(self) -> P40DeviceInfo | None:
        """Get device information."""
        serial_number = await self.reported_serial()
        version = await self.api_version()

        # The host's wallbox, from a request that needs the login: its model, and its serial
        # number where /serialnumber gave none. Without it this is no usable connection.
        own = self._own_wallbox(await self._request("GET", "/v2/wallboxes"), serial_number)
        serial_number = serial_number or (own or {}).get("serialNumber")
        if not own or not serial_number:
            _LOGGER.warning("The P40 at %s does not list its own wallbox", self._host)
            return None

        return P40DeviceInfo(
            device_id=str(serial_number),
            model=own.get("model") or "KEBA P40",
            sw_version=version,
            webconfigurl=f"https://{self._host}:8443",
            # For the device page only: a wallbox that does not say leaves them empty
            hw_version=config_value(
                await self._request("GET", "/v2/configs/system/device_info"), "revision"
            ),
            mac_addresses=network_macs(await self._request("GET", "/v2/configs/network")),
        )

    @staticmethod
    def _own_wallbox(response: Any, serial_number: str | None) -> dict | None:
        """The host's wallbox in its answer to /v2/wallboxes: the one with its serial number,
        or the only one while that number is unknown. Never a guess: commands go to it."""
        # A dict with the list under 'wallboxes', or the list itself
        wallboxes = response.get("wallboxes") if isinstance(response, dict) else response
        if not wallboxes or not isinstance(wallboxes, list):
            return None
        if not serial_number:  # not known from elsewhere: only a lone wallbox can be it
            return wallboxes[0] if len(wallboxes) == 1 else None
        return next((w for w in wallboxes if str(w.get("serialNumber")) == serial_number), None)

    async def get_wallbox(
        self, serial_number: str | None = None, prefer: str | None = None
    ) -> dict | None:
        """Get a wallbox by serial number, or the host's own one.

        A host can list several wallboxes; `prefer` names the serial number to pick from
        that list. Without a match it is none of them: commands must not go to a guess.
        """
        if serial_number:
            return await self._request("GET", f"/v2/wallboxes/{serial_number}")

        return self._own_wallbox(await self._request("GET", "/v2/wallboxes"), prefer)

    async def get_wallbox_state(self, serial_number: str) -> P40WallboxState | None:
        """Get current wallbox state."""
        data = await self.get_wallbox(serial_number)
        if not data or "state" not in data:  # not an answer to show as a state
            return None

        # Parse meter info
        meter_data = data.get("meter")
        meter = None
        if meter_data:
            meter = P40MeterInfo(
                # A reading the wallbox leaves out stays unknown: 0 would be a wrong reading
                meter_value=meter_data.get("meterValue"),
                total_active_power=meter_data.get("totalActivePower"),
                total_power_factor=meter_data.get("totalPowerFactor"),
                phases_supported=meter_data.get("phasesSupported"),
                current_offered=meter_data.get("currentOffered"),
                temperature=meter_data.get("temperature"),
                lines=meter_data.get("lines") or [],
            )

        return P40WallboxState(
            number=data.get("number", 1),
            serial_number=data.get("serialNumber", serial_number),
            state=data["state"],
            vehicle_plugged=data.get("vehiclePlugged"),
            authorization_enabled=data.get("authorizationEnabled"),
            session_active=data.get("sessionActive"),
            meter=meter,
            max_phases=data.get("maxPhases"),  # no guess: the power limit is reckoned from it
            max_current=data.get("maxCurrent"),
            phase_used=data.get("phaseUsed"),
            ip_address=data.get("ipAddress", ""),
            model=data.get("model"),
            firmware_version=data.get("firmwareVersion"),  # of the base I/O board
            firmware_version_metering=data.get("firmwareVersionMetering"),
            firmware_version_safety=data.get("firmwareVersionSafety"),
            error_code=data.get("errorCode"),
            alias=data.get("alias"),
            x2active=data.get("x2active"),
            x11active=data.get("x11active"),
            x12active=data.get("x12active"),
            permanently_locked=data.get("permanentlyLocked"),
        )

    @staticmethod
    def _accepted(result: Any, serial_number: str | None = None) -> bool:
        """Whether the wallbox took a command. Anything but an explicit yes counts as refused.

        Commands answer {"acceptStatus": "ACCEPTED" | "REJECTED" | ...}. Start and stop answer
        with the wallbox itself instead: pass its serial number to take that as a yes.
        """
        if not isinstance(result, dict):
            return False
        if "acceptStatus" in result:
            return result["acceptStatus"] == "ACCEPTED"
        return serial_number is not None and str(result.get("serialNumber")) == str(serial_number)

    async def start_charging(self, serial_number: str, token_id: str | None = None) -> bool:
        """Start charging, with the given token (the `id` query parameter) or the wallbox's default."""
        result = await self._request(
            "POST",
            f"/v2/wallboxes/{serial_number}/start-charging",
            params={"id": token_id} if token_id else None,
        )
        return self._accepted(result, serial_number)

    async def stop_charging(self, serial_number: str) -> bool:
        """Stop charging."""
        result = await self._request("POST", f"/v2/wallboxes/{serial_number}/stop-charging")
        return self._accepted(result, serial_number)

    async def change_availability(self, serial_number: str, available: bool) -> bool:
        """Put the wallbox in service, or out of it (its state is UNAVAILABLE then)."""
        result = await self._request(
            "POST",
            f"/v2/wallboxes/{serial_number}/change-availability",
            {"available": available},
        )
        return self._accepted(result, serial_number)  # it answers with the wallbox itself

    async def get_load_management_config(self, key: str | None = None) -> dict | None:
        """Get load management configuration.

        Args:
            key: Specific config key to get, or None to get all configs.
                 Available keys: max_available_current, min_default_current,
                 nominal_voltage, nominal_frequency, failsafe_current_serial_1, etc.

        Returns:
            Configuration value(s) or None on error.
        """
        if key:
            return await self._request("GET", f"/v2/configs/lmgmt/{key}")
        return await self._request("GET", "/v2/configs/lmgmt/")

    async def set_load_management_config(self, configs: list[dict]) -> bool:
        """Set load management configuration.

        Args:
            configs: List of config dicts with 'key' and 'value'.
                     Example: [{"key": "max_available_current", "value": 8000}]
                     Available keys: max_available_current, min_default_current,
                     failsafe_current_serial_1, etc. Values in mA for currents.

        Returns:
            True if successful, False otherwise.
        """
        json_data = {"configs": configs}
        result = await self._request("PUT", "/v2/configs/lmgmt/", json_data)
        return self._accepted(result)

    async def package_version(self) -> str | None:
        """The installed software package, e.g. "1.5.4": what KEBA calls the firmware version
        and what an update replaces. None when the wallbox does not say."""
        return config_value(
            await self._request("GET", "/v2/configs/system/application_version_package"),
            "application_version_package",
        )

    async def check_update(self, language: str = "en") -> dict | None:
        """Have the wallbox ask KEBA's portal for an update, as the KEBA app does.

        The update it offers (its "location" and how to verify it), {} when it offers none,
        None when the check failed (the wallbox is offline, the portal does not answer).
        """
        no_update: dict = {}  # only the 204 answer is this object: an empty 200 is a failure
        result = await self._request(
            "POST", "/v2/updates/portal/check", {"language": language}, on_204=no_update
        )
        if result is no_update or (isinstance(result, dict) and result.get("location")):
            return result
        return None

    async def request_update(self, offer: dict) -> bool:
        """Have the wallbox download, verify and install the update its check offered.

        What the KEBA app sends: the offer without its download and install dates, so the
        wallbox starts at once. It reboots when it is done.
        """
        body = {key: offer[key] for key in UPDATE_REQUEST_KEYS if offer.get(key) is not None}
        return self._accepted(await self._request("POST", "/v2/updates/request", body))

    async def update_status(self) -> dict | None:
        """How far a requested update is: {"updateProcessStatus": ..., "firmwareDownloadPercent": ...}."""
        return await self._request("GET", "/v2/updates/request/status")

    def _parse_session(self, data: dict) -> P40SessionInfo:
        """Parse session data from API response."""
        return P40SessionInfo(
            id=data.get("id"),
            wallbox_number=data.get("wallboxNumber", 0),
            wallbox_serial_number=data.get("wallboxSerialNumber", ""),
            wallbox_alias=data.get("wallboxAlias"),
            status=data.get("status", ""),
            starting_meter_value=data.get("startingMeterValue"),
            start_date=data.get("startDate", 0),
            energy_consumed=data.get("energyConsumed"),
            energy_consumed_in_kwh=data.get("energyConsumedInKwh"),
            duration=data.get("duration"),
            token_id=data.get("tokenId"),
            ending_meter_value=data.get("endingMeterValue"),
            end_date=data.get("endDate"),
            termination_reason=data.get("terminationReason"),
            transaction_token=data.get("transactionToken"),
        )

    async def get_sessions(
        self,
        serial_number: str | None = None,
        limit: int = 10,
        order_field: str = "SESSION_START_DATE",
        order_dir: str = "DESC",
    ) -> list[P40SessionInfo] | None:
        """Get charging sessions. None when the request failed.

        Args:
            serial_number: Filter by wallbox serial number
            limit: Maximum number of sessions to return
            order_field: Field to order by (default: SESSION_START_DATE)
            order_dir: Order direction ASC or DESC (default: DESC)

        Returns:
            List of P40SessionInfo objects
        """
        params = {
            "limit": str(limit),
            "orderField": order_field,
            "orderDir": order_dir,
        }
        if serial_number:
            params["filters"] = f"SOCKET_SERIAL_NUMBER={serial_number}"

        data = await self._request("GET", "/v2/sessions", params=params)
        if data is None:
            return None

        # API returns {'sessions': [...]} not a direct list
        sessions_list = data.get("sessions", []) if isinstance(data, dict) else data
        if not isinstance(sessions_list, list):
            return []

        return [self._parse_session(session) for session in sessions_list]

    async def reboot(self) -> bool:
        """Reboot the whole wallbox system (POST /v2/systems/reboot)."""
        return self._accepted(await self._request("POST", "/v2/systems/reboot"))

    async def unlock_socket(self, serial_number: str) -> bool:
        """Unlock the charging socket (only for socket/plug versions, not cable versions).

        Args:
            serial_number: The serial number of the wallbox

        Returns:
            True if successful, False otherwise
        """
        result = await self._request("POST", f"/v2/wallboxes/{serial_number}/unlock")
        return self._accepted(result)
