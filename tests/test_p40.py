"""Tests for the P40 integration: polling/auth load on the wallbox, config flow, takeover.

Needs: pytest-homeassistant (not next to pytest-homeassistant-custom-component).
"""

import asyncio
import hashlib
import json
import logging
import time
from datetime import datetime, timezone
from ipaddress import ip_address
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState, ConfigFlow
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.discovery_flow import DiscoveryKey
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
from pytest_homeassistant.common import (
    MockConfigEntry,
    MockModule,
    mock_config_flow,
    mock_integration,
    mock_platform,
)
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMockResponse
from yarl import URL

from custom_components.keba_kecontact_p40 import (
    p40_api as api,
    p40_charging_station as station,
)
from custom_components.keba_kecontact_p40.const import DOMAIN, OLD_DOMAIN
from custom_components.keba_kecontact_p40.diagnostics import async_get_config_entry_diagnostics

PKG = "custom_components.keba_kecontact_p40"
BASE = "https://wb:8443"


def _session(status, end_date=None, sid=1, energy=0):
    return api.P40SessionInfo(
        id=sid, wallbox_number=1, wallbox_serial_number="1", wallbox_alias=None, status=status,
        starting_meter_value=0, start_date=0, energy_consumed=energy, energy_consumed_in_kwh=None,
        duration=None, token_id=None, ending_meter_value=None, end_date=end_date,
        termination_reason=None, transaction_token=None,
    )


def _client(http):
    client = api.P40ApiClient("wb", session=http.create_session(asyncio.get_running_loop()))
    client._access_token, client._refresh_token = "old", "refresh"
    client._username, client._password = "admin", "pw"
    return client


def _calls(http, method, path):
    """The (method, url, json, headers) of each matching request the client made."""
    return [c for c in http.mock_calls if (c[0].upper(), c[1]) == (method, URL(BASE + path))]


def test_backoff_doubles_to_cap_and_resets():
    delays, d = [], station.POLL_INTERVAL
    for _ in range(6):
        d = station.next_poll_delay(d, ok=False)
        delays.append(d)
    assert delays == [30, 60, 120, 240, 300, 300]
    assert station.next_poll_delay(300, ok=True) == station.POLL_INTERVAL


def test_split_sessions_picks_active_and_last_closed():
    sessions = [_session("PWM_CHARGING", sid=3), _session("CLOSED", end_date=5, sid=2),
                _session("CLOSED", end_date=4, sid=1)]
    active, closed = station.split_sessions(sessions)
    assert (active.id, closed.id) == (3, 2)
    assert station.split_sessions([]) == (None, None)


@pytest.mark.asyncio
async def test_concurrent_refreshes_hit_the_wallbox_once(aioclient_mock):
    client = _client(aioclient_mock)

    async def answer_later(method, url, data):
        await asyncio.sleep(0)  # the second refresh must arrive while the first is in flight
        return AiohttpClientMockResponse(method, url, json={"accessToken": "new"})

    aioclient_mock.post(BASE + "/v2/jwt/refresh", side_effect=answer_later)
    results = await asyncio.gather(
        client._refresh_access_token("old"), client._refresh_access_token("old")
    )
    assert results == [True, True]
    assert len(_calls(aioclient_mock, "POST", "/v2/jwt/refresh")) == 1
    assert not _calls(aioclient_mock, "POST", "/v2/jwt/login")
    assert client._access_token == "new" and client._refresh_token == "refresh"
    await client._session.close()


@pytest.mark.asyncio
async def test_rate_limited_refresh_does_not_log_in_again(aioclient_mock):
    client = _client(aioclient_mock)
    aioclient_mock.post(BASE + "/v2/jwt/refresh", status=503, text="<html>nginx</html>")
    assert await client._refresh_access_token("old") is False
    assert not _calls(aioclient_mock, "POST", "/v2/jwt/login")
    await client._session.close()


@pytest.mark.asyncio
async def test_rejected_refresh_token_logs_in_again(aioclient_mock):
    client = _client(aioclient_mock)
    aioclient_mock.post(BASE + "/v2/jwt/refresh", status=401, json={"msg": "Token has expired"})
    aioclient_mock.post(BASE + "/v2/jwt/login", json={"accessToken": "a2", "refreshToken": "r2"})
    assert await client._refresh_access_token("old") is True
    assert (client._access_token, client._refresh_token) == ("a2", "r2")
    await client._session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("serial", "version", "expected"),
    [
        ((200, '"12345678"'), None, True),
        ((500, "Internal Server Error"), (200, '"2.5.0"'), True),  # firmware 2.4.0
        ((200, "<html>Sign in</html>"), (200, "<html>Sign in</html>"), False),
        ((401, ""), (401, ""), False),
        ((404, ""), (404, ""), False),
    ],
)
async def test_is_p40_reads_the_answer_not_only_the_status(
    aioclient_mock, serial, version, expected
):
    client = _client(aioclient_mock)
    for path, answer in (("/serialnumber", serial), ("/version", version)):
        if answer:
            aioclient_mock.get(BASE + path, status=answer[0], text=answer[1])
    assert await client.is_p40() is expected
    await client._session.close()


async def test_get_wallbox_prefers_the_serial_it_is_given(aioclient_mock):
    client = _client(aioclient_mock)
    aioclient_mock.get(
        BASE + "/v2/wallboxes", json={"wallboxes": [{"serialNumber": "1"}, {"serialNumber": "2"}]}
    )
    assert (await client.get_wallbox(prefer="2"))["serialNumber"] == "2"
    # Commands go to the wallbox found here: never to a guess among several
    assert await client.get_wallbox(prefer="9") is None
    assert await client.get_wallbox() is None
    aioclient_mock.clear_requests()
    aioclient_mock.get(BASE + "/v2/wallboxes", json={"wallboxes": [{"serialNumber": "1"}]})
    assert await client.get_wallbox(prefer="9") is None  # the only one, but another wallbox
    assert (await client.get_wallbox())["serialNumber"] == "1"
    await client._session.close()


@pytest.mark.parametrize(
    ("serial", "wallboxes", "expected"),
    [
        ((200, "1"), (200, [{"serialNumber": "1", "model": "M"}]), ("1", "M")),
        ((200, '"1"'), (200, [{"serialNumber": "1", "model": "M"}]), ("1", "M")),  # JSON string
        ((200, "2"), (200, [{"serialNumber": "1"}, {"serialNumber": "2", "model": "M"}]), ("2", "M")),
        ((500, ""), (200, [{"serialNumber": "1", "model": "M"}]), ("1", "M")),  # firmware 2.4.0
        # which of several is the host's own cannot be told: no identity from a guess
        ((500, ""), (200, [{"serialNumber": "1"}, {"serialNumber": "2"}]), None),
        ((200, "9"), (200, [{"serialNumber": "1"}, {"serialNumber": "2"}]), None),
        # the serial number is public; without the request that needs the login it is no proof
        ((200, "9"), (200, [{"serialNumber": "1"}]), None),  # the only one, but another one
        ((200, "1"), (500, []), None),
        ((200, "1"), (200, []), None),
    ],
)
async def test_device_identity_needs_the_wallbox_it_names(aioclient_mock, serial, wallboxes, expected):
    client = _client(aioclient_mock)
    aioclient_mock.get(BASE + "/serialnumber", status=serial[0], text=serial[1])
    aioclient_mock.get(BASE + "/version", text='"2.5.1"')
    aioclient_mock.get(BASE + "/v2/wallboxes", status=wallboxes[0], json={"wallboxes": wallboxes[1]})
    aioclient_mock.get(BASE + "/v2/configs/system/device_info", status=500)
    aioclient_mock.get(BASE + "/v2/configs/network", status=500)
    info = await client.get_device_info()
    assert (info and (info.device_id, info.model)) == expected
    # what only the device page shows is left empty by a wallbox that does not say
    assert info is None or (info.hw_version, info.mac_addresses) == (None, ())
    await client._session.close()


KEY = "KC-P40-16EU0-C6S1AM00-LS1R1101BL0-BK00"


@pytest.mark.parametrize(
    ("model", "words"),
    [
        # keys and descriptions as KEBA's product overviews pair them
        (KEY, "KeContact P40 Black (11kW-3phase | cable 6m | BLE-WLAN | RFID | MID)"),
        (
            "KC-P40-16EU0-C6S1AE00-LS1R1101BL0-WH00",
            "KeContact P40 White (11kW-3phase | cable 6m | BLE-WLAN | RFID)",
        ),
        (  # 32 A, and no Pro
            "KC-P40-32EU0-C613AM00-LS1R1101BL0-WH00",
            "KeContact P40 White (7.4kW-1phase | cable 6m | BLE-WLAN | RFID | MID)",
        ),
        (
            "KC-P40-32EU0-C613AMP0-LS1R1111BL0-BK00",
            "KeContact P40 Pro Black (7.4kW-1phase | cable 6m | BLE-WLAN-LTE | RFID-15118 | MID)",
        ),
        (
            "KC-P40-32EU0-C6S3ALP0-LS1R1101BL0-WH00",
            "KeContact P40 Pro White (22kW-3phase | cable 6m | BLE-WLAN | RFID-15118 | MessEV)",
        ),
        # as shops list them: 16 A models with the PLC module are sold as a P40
        (
            "KC-P40-16EU0-S0S3AEP0-LS1R1101BL0-WH00",
            "KeContact P40 White (11kW-3phase | socket | BLE-WLAN | RFID-15118)",
        ),
        (
            "KC-P40-32EU0-S0S3ALP0-LS1R1111BL0-BK00",
            "KeContact P40 Pro Black (22kW-3phase | socket | BLE-WLAN-LTE | RFID-15118 | MessEV)",
        ),
        (  # the company car edition: three phases without switching, no touch button
            "KC-P40-16EU0-C631ALP0-LS1R11010L0-WHCC",
            "KeContact P40 White Dienstwagen (11kW-3phase | cable 6m | BLE-WLAN | RFID-15118 | MessEV)",
        ),
        # the key of KEBA's Modbus guide: a colour code the overviews do not name
        (
            "KC-P40-32EU0-C633ALP0-LS1R1111BL0-CL00",
            "KeContact P40 Pro (22kW-3phase | cable 6m | BLE-WLAN-LTE | RFID-15118 | MessEV)",
        ),
        # cut short, or with values KEBA's table does not name: what is there is read
        ("KC-P40-32EU0-R0", "KeContact P40 (socket)"),
        ("KC-P40-16EU0-N0S1", "KeContact P40 (11kW-3phase | cable)"),  # no cable attached
        ("KC-P40-16EU0-", "KeContact P40"),
        ("KC-P40-20EU0-X9X3AXP0-0000000-ZZ", "KeContact P40"),
        ("KC-P30-16EU0-C6", "KC-P30-16EU0-C6"),  # another family: as it is
        ("KEBA P40", "KEBA P40"),
        ("", ""),
    ],
)
def test_the_product_key_reads_as_a_model_in_words(model, words):
    assert api.P40DeviceInfo(device_id="1", model=model).model_name == words


async def test_the_device_page_gets_revision_and_the_addresses_in_use(aioclient_mock):
    client = _client(aioclient_mock)
    aioclient_mock.get(BASE + "/serialnumber", text="1")
    aioclient_mock.get(BASE + "/version", text='"2.6.0"')
    aioclient_mock.get(BASE + "/v2/wallboxes", json={"wallboxes": [{"serialNumber": "1", "model": KEY}]})
    aioclient_mock.get(
        BASE + "/v2/configs/system/device_info",
        json={"configs": [{"key": "revision", "value": "07"}, {"key": "wallboxmodel", "value": KEY}]},
    )
    up = "UP,BROADCAST,RUNNING,MULTICAST"
    aioclient_mock.get(
        BASE + "/v2/configs/network",
        json={"data": [
            {"name": "eth0", "state": up, "ipv4Addr": "192.0.2.7", "macAddr": "00:60:B5:00:00:01"},
            {"name": "lo", "state": "UP,LOOPBACK,RUNNING", "ipv4Addr": "127.0.0.1", "macAddr": "00:00:00:00:00:00"},
            # not connected, but its own too: the list does not change with the connection
            {"name": "wlan0", "state": "BROADCAST,MULTICAST", "ipv4Addr": None, "macAddr": "00:60:B5:00:00:02"},
            {"name": "eth1", "state": up, "ipv4Addr": "192.0.2.8", "macAddr": "not an address"},
            {"name": "eth2", "state": up, "ipv4Addr": "192.0.2.9", "macAddr": None},
            "no interface",
        ]},
    )
    info = await client.get_device_info()
    assert (info.hw_version, info.mac_addresses) == (
        "07", ("00:60:b5:00:00:01", "00:60:b5:00:00:02"),
    )
    assert api.network_macs({"data": "none"}) == api.network_macs([]) == ()
    await client._session.close()


async def test_login_without_a_token_is_no_login_and_its_answer_is_not_logged(
    aioclient_mock, caplog
):
    client = _client(aioclient_mock)
    aioclient_mock.post(BASE + "/v2/jwt/login", json={"msg": "ok"})
    aioclient_mock.post(BASE + "/v2/jwt/refresh", json={"msg": "ok"})
    assert await client.login(password="pw") is False
    assert await client._refresh_access_token("old") is False
    # The token in use stays: without one, no later request would be sent to log in again
    assert (client._access_token, client._refresh_token) == ("old", "refresh")
    aioclient_mock.clear_requests()
    aioclient_mock.post(BASE + "/v2/jwt/login", content=b'\xff{"accessToken": "TOKEN-A"}')
    assert await client.login(password="pw") is False
    assert "TOKEN-A" not in caplog.text  # a decoding error quotes the whole answer
    await client._session.close()


@pytest.mark.parametrize(("status", "rejected"), [(401, True), (503, False), (500, False)])
async def test_login_tells_a_rejected_password_from_a_wallbox_that_fails(
    aioclient_mock, caplog, status, rejected
):
    client = _client(aioclient_mock)
    aioclient_mock.post(BASE + "/v2/jwt/login", status=status, text="secret answer")
    if rejected:
        with pytest.raises(api.P40AuthError):
            await client.login(password="pw")
    else:
        assert await client.login(password="pw") is False  # tried again later
    assert "secret answer" not in caplog.text
    await client._session.close()


async def test_rejected_password_while_polling_raises_and_logout_survives_it(aioclient_mock):
    client = _client(aioclient_mock)
    aioclient_mock.get(BASE + "/v2/wallboxes/1", status=401)
    aioclient_mock.post(BASE + "/v2/jwt/logout", status=401)
    aioclient_mock.post(BASE + "/v2/jwt/refresh", status=401)
    aioclient_mock.post(BASE + "/v2/jwt/login", status=401)
    with pytest.raises(api.P40AuthError):
        await client.get_wallbox_state("1")
    await client.close()  # unloading the entry must not fail on it
    await client._session.close()


async def test_an_answer_that_is_no_json_is_a_failed_request(aioclient_mock):
    client = _client(aioclient_mock)
    aioclient_mock.get(BASE + "/v2/configs/lmgmt/", text="<html>maintenance</html>")
    assert await client.get_load_management_config() is None
    await client._session.close()


async def test_start_charging_sends_the_token_as_query_parameter(aioclient_mock, caplog):
    caplog.set_level(logging.DEBUG)
    client = _client(aioclient_mock)
    aioclient_mock.post(BASE + "/v2/wallboxes/1/start-charging", json={"serialNumber": "1"})
    assert await client.start_charging("1", "A2D80F8E") is True
    method, url, body, _ = aioclient_mock.mock_calls[-1]
    assert (dict(url.query), body) == ({"id": "A2D80F8E"}, None)
    assert await client.start_charging("1") is True
    assert not aioclient_mock.mock_calls[-1][1].query

    # The token is a credential: not in the log, also not when a request fails or lists it
    aioclient_mock.clear_requests()
    aioclient_mock.post(  # aiohttp's errors quote the URL of the request
        BASE + "/v2/wallboxes/1/start-charging",
        exc=aiohttp.ClientError(f"url='{BASE}/v2/wallboxes/1/start-charging?id=A2D80F8E'"),
    )
    assert await client.start_charging("1", "A2D80F8E") is False
    aioclient_mock.get(BASE + "/v2/sessions", json={"sessions": [{"id": 7, "tokenId": "A2D80F8E"}]})
    assert [s.token_id for s in await client.get_sessions("1")] == ["A2D80F8E"]
    assert "Error during request" in caplog.text and "A2D80F8E" not in caplog.text
    await client._session.close()


async def test_failed_session_request_and_left_out_readings_are_not_empty_answers(aioclient_mock):
    client = _client(aioclient_mock)
    aioclient_mock.get(BASE + "/v2/sessions", status=500, text="Internal Server Error")
    assert await client.get_sessions("1") is None
    aioclient_mock.get(
        BASE + "/v2/wallboxes/1",
        json={"serialNumber": "1", "state": "IDLE", "meter": {"lines": []}},
    )
    state = await client.get_wallbox_state("1")
    meter = state.meter
    assert (meter.meter_value, meter.total_active_power, meter.current_offered) == (None,) * 3
    # Flags the wallbox leaves out are unknown, not "off"
    assert (state.vehicle_plugged, state.session_active, state.x11active) == (None,) * 3
    assert (state.phase_used, state.model) == (None, None)  # not an empty text
    assert state.max_phases is None  # not three: the power limit is reckoned from it
    session = client._parse_session({})
    assert (session.id, session.energy_consumed) == (None, None)  # not session 0 with 0 Wh
    aioclient_mock.clear_requests()
    aioclient_mock.get(BASE + "/v2/wallboxes/1", json={"serialNumber": "1"})
    assert await client.get_wallbox_state("1") is None  # no state: not an answer to show
    await client._session.close()


async def test_start_and_stop_take_only_the_wallbox_they_asked_as_a_yes(aioclient_mock):
    client = _client(aioclient_mock)
    for command in ("start-charging", "stop-charging"):
        aioclient_mock.post(BASE + f"/v2/wallboxes/1/{command}", json={"serialNumber": "2"})
    assert await client.start_charging("1") is False
    assert await client.stop_charging("1") is False
    await client._session.close()


@pytest.mark.parametrize(
    ("status", "answer", "accepted"),
    [
        (200, {"acceptStatus": "ACCEPTED", "status": 200}, True),
        (200, {"acceptStatus": "REJECTED", "status": 200}, False),
        (200, {}, False),
        (200, {"status": 400, "msg": "failed"}, False),
        (200, False, False),
        (400, {"acceptStatus": "FAILED", "status": 400}, False),
        (501, {"msg": "not implemented"}, False),
    ],
)
async def test_a_command_counts_only_when_the_wallbox_accepts_it(
    aioclient_mock, status, answer, accepted
):
    client = _client(aioclient_mock)
    aioclient_mock.put(BASE + "/v2/configs/lmgmt/", status=status, json=answer)
    aioclient_mock.post(BASE + "/v2/wallboxes/1/unlock", status=status, json=answer)
    aioclient_mock.post(BASE + "/v2/wallboxes/1/stop-charging", status=status, json=answer)
    aioclient_mock.post(BASE + "/v2/systems/reboot", status=status, json=answer)
    configs = [{"key": "max_available_current", "value": 10000}]
    assert await client.set_load_management_config(configs) is accepted
    assert aioclient_mock.mock_calls[-1][2] == {"configs": configs}
    assert await client.unlock_socket("1") is accepted
    assert await client.stop_charging("1") is accepted
    assert await client.reboot() is accepted
    await client._session.close()


async def test_close_logs_out_with_refresh_token(aioclient_mock):
    client = _client(aioclient_mock)
    aioclient_mock.post(BASE + "/v2/jwt/logout", json={"acceptStatus": "ACCEPTED"})
    await client.close()
    ((_, _, body, headers),) = _calls(aioclient_mock, "POST", "/v2/jwt/logout")
    assert body == {"refreshToken": "refresh"}
    assert headers["Authorization"] == "Bearer old"
    assert not client._session.closed  # the session is the caller's: the client leaves it open
    await client._session.close()
    assert client._access_token is None and client._refresh_token is None


# --- coordinator (needs pytest-homeassistant for the `hass` fixture) ---

class FakeApi:
    """Stand-in for P40ApiClient: scripted wallbox answers, counts calls."""

    def __init__(self):
        self.states = []  # popped per poll; None = wallbox failed
        self.sessions = []
        self.session_calls = 0
        self.reboot_ok = True
        self.limit = "16000"  # a string, as the wallbox sends it; None = the read fails
        self.voltage = "230"
        self.commands_ok = True
        self.commands = []
        self.package = "1.5.4"
        self.offer = {}  # what the portal offers; {} = nothing newer, None = the check failed
        self.update_states = []  # popped per status read of a requested update
        self.status_reads = 0

    async def package_version(self):
        self.package_reads = getattr(self, "package_reads", 0) + 1
        return self.package

    rest_api = "2.5.1"

    async def api_version(self):
        return self.rest_api

    async def check_update(self, language="en"):
        self.commands.append(("check", language))
        await asyncio.sleep(0)  # the portal takes its time: other calls run meanwhile
        return self.offer

    async def request_update(self, offer):
        return await self._command("install", offer)

    async def update_status(self):
        self.status_reads += 1
        return self.update_states.pop(0) if self.update_states else {"updateProcessStatus": "INSTALLED"}

    async def get_wallbox_state(self, serial):
        state = self.states.pop(0)
        if isinstance(state, Exception):
            raise state
        return state

    async def get_load_management_config(self, key=None):
        if self.limit is None:
            return None
        return {"configs": [
            {"key": "max_available_current", "value": self.limit},
            {"key": "nominal_voltage", "value": self.voltage},
        ]}

    async def get_sessions(self, serial, limit=10, **kwargs):
        self.session_calls += 1
        return self.sessions

    async def _command(self, *args):
        self.commands.append(args)
        if isinstance(self.commands_ok, Exception):
            raise self.commands_ok
        return self.commands_ok

    start_charging = stop_charging = unlock_socket = set_load_management_config = _command
    change_availability = _command

    async def reboot(self):
        if isinstance(self.commands_ok, Exception):
            raise self.commands_ok
        return self.reboot_ok


def _state(state="IDLE", **kwargs):
    values = dict(
        number=1, serial_number="1", state=state, vehicle_plugged=False, authorization_enabled=False,
        session_active=False, meter=None, max_phases=3, max_current=16000, phase_used="",
        ip_address="", model="", firmware_version=None, error_code=None, alias=None,
    )
    return api.P40WallboxState(**values | kwargs)


def _meter(lines, value=None, offered=None):
    return api.P40MeterInfo(
        meter_value=value, total_active_power=None, total_power_factor=None, phases_supported=None,
        current_offered=offered, temperature=None, lines=lines,
    )


def _station(hass, fake):
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    return station.P40ChargingStation(hass, entry, fake, "1")


async def test_coordinator_backs_off_and_recovers(hass):
    fake = FakeApi()
    fake.states = [None, None, _state()]
    cs = _station(hass, fake)
    intervals = []
    for _ in range(3):
        await cs.coordinator.async_refresh()
        intervals.append(cs.coordinator.update_interval.total_seconds())
        if not cs.coordinator.last_update_success:
            assert cs.get_value("State") is None  # entities show unavailable, not frozen data
    assert intervals == [30, 60, station.POLL_INTERVAL]
    assert cs.coordinator.last_update_success and cs.get_value("Raw State") == "IDLE"
    await cs.close()


async def test_rejected_password_while_polling_asks_for_it_instead_of_retrying(hass):
    fake = FakeApi()
    fake.states = [api.P40AuthError("rejected")]
    cs = _station(hass, fake)
    with pytest.raises(ConfigEntryAuthFailed):  # the coordinator then stops polling
        await cs._async_update_data()
    await cs.close()


@pytest.mark.parametrize("command", [lambda cs: cs.stop(), lambda cs: cs.restart()])
async def test_rejected_password_on_a_command_asks_for_it_without_waiting_for_a_poll(
    hass, enable_custom_integrations, command
):
    fake = FakeApi()
    fake.commands_ok = api.P40AuthError("rejected")
    entry = MockConfigEntry(domain=DOMAIN, unique_id="1", data={"host": "wb"})
    entry.add_to_hass(hass)
    cs = station.P40ChargingStation(hass, entry, fake, "1")
    with pytest.raises(api.P40AuthError):
        await command(cs)
    await hass.async_block_till_done()
    (flow,) = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flow["context"]["source"] == "reauth"
    await cs.close()


async def test_refresh_button_raises_when_the_wallbox_does_not_answer(hass):
    fake = FakeApi()
    fake.states = [_state(), None]
    cs = _station(hass, fake)
    await cs.request_data()
    with pytest.raises(HomeAssistantError):
        await cs.request_data()
    await cs.close()


async def test_what_the_wallbox_does_not_say_reads_unknown(hass):
    from homeassistant.components.lock import LockEntityDescription

    from custom_components.keba_kecontact_p40.lock import KebaLock

    fake = FakeApi()
    fake.sessions = []
    fake.states = [
        _state("UNRECOVERABLE_ERROR", vehicle_plugged=None, session_active=None,
               x11active=None, x2active=True),
        _state(session_active=True, meter=_meter([], value=2_500_000)),
    ]
    cs = _station(hass, fake)
    cs._device_info = api.P40DeviceInfo(device_id="1")
    lock = KebaLock(cs, LockEntityDescription(key="Authreq"))
    await cs.coordinator.async_refresh()
    await lock.async_update()
    # An error state has no legacy code: not 0, which is idle
    assert (cs.get_value("State"), cs.get_value("State_details")) == (None, "error")
    assert (cs.get_value("Plug"), cs.get_value("Authreq"), cs.get_value("Output")) == (None,) * 3
    assert (cs.get_value("X2 phaseSwitch"), lock.is_locked) == (1, None)
    assert cs.get_value("E pres") is None  # no session known: not 0 kWh

    fake.sessions = [_session("PWM_CHARGING")]
    fake.sessions[0].starting_meter_value = None  # the wallbox left it out
    await cs.coordinator.async_refresh()
    await lock.async_update()
    assert cs.coordinator.last_update_success and lock.is_locked is False
    assert (cs.get_value("E start"), cs.get_value("E pres")) == (None, None)
    await cs.close()


async def test_sessions_are_read_again_after_a_poll_that_failed(hass):
    fake = FakeApi()
    fake.states = [_state(), None, _state()]
    cs = _station(hass, fake)
    for _ in range(3):
        await cs.coordinator.async_refresh()
    assert fake.session_calls == 2  # the state looks unchanged, but a session may have passed
    await cs.close()


def test_unlock_button_is_for_socket_models_and_the_lock_sensor_reads_on_as_locked():
    from custom_components.keba_kecontact_p40.binary_sensor import SENSOR_TYPES
    from custom_components.keba_kecontact_p40.button import _is_socket_version

    assert _is_socket_version("KC-P40-32EU0-S0S1AM00-LS1R1101BL0-BK00")
    assert _is_socket_version("KC-P40-32EU0-R0S3AM00-LS1R1101BL0-BK00")  # socket with shutter
    assert not _is_socket_version("KC-P40-16EU0-C6S1AM00-LS1R1101BL0-BK00")
    # With the lock device class Home Assistant would show "on" as unlocked
    assert next(d for d in SENSOR_TYPES if d.key == "Plug_locked").device_class is None


async def test_sessions_only_fetched_when_state_changes(hass):
    fake = FakeApi()
    fake.states = [_state(), _state(), _state("CHARGING")]
    cs = _station(hass, fake)
    for _ in range(3):
        await cs.coordinator.async_refresh()
    assert fake.session_calls == 2  # first poll + state change, not the unchanged poll in between
    await cs.close()


async def test_sessions_are_not_looked_up_forever_for_a_session_that_is_not_listed(hass):
    fake = FakeApi()
    fake.states = [_state(session_active=True) for _ in range(8)]
    cs = _station(hass, fake)
    for _ in range(8):
        await cs.coordinator.async_refresh()
    assert fake.session_calls == station.SESSION_LOOKUPS
    await cs.close()


async def test_session_lookups_start_over_with_each_session(hass):
    fake = FakeApi()
    active = [_state(session_active=True)]
    fake.states = [_state()] + active * 2 + [_state()] + active * 4
    cs = _station(hass, fake)
    for _ in range(8):
        await cs.coordinator.async_refresh()
    # first poll, two lookups for the session that went away, one for how it ended,
    # three for the next one
    assert fake.session_calls == 1 + 2 + 1 + station.SESSION_LOOKUPS
    await cs.close()


async def test_failed_limit_read_shows_unknown_and_is_read_again_soon(hass):
    fake = FakeApi()
    fake.states = [_state() for _ in range(5)]
    cs = _station(hass, fake)
    clock = SimpleNamespace(now=1000.0)
    with patch.object(station, "time", SimpleNamespace(monotonic=lambda: clock.now)):
        await cs.coordinator.async_refresh()
        assert cs.get_value("Curr user") == 16.0
        fake.limit = "10000"
        fake.states[0:0] = [None, _state()]
        await cs.set_current_max_permanent(10)  # accepted, but the wallbox does not answer
        await cs.coordinator.async_refresh()  # the next poll still reads the limit again
        assert cs.get_value("Curr user") == 10.0  # not the 16 A from before

        fake.limit = None
        await cs.set_current_max_permanent(12)  # accepted, but the read of the limit fails
        assert cs.get_value("Curr user") is None
        fake.limit = "10000"
        clock.now += station.SLOW_RETRY - 1
        await cs.coordinator.async_refresh()
        assert cs.get_value("Curr user") is None
        clock.now += 1
        await cs.coordinator.async_refresh()
        assert cs.get_value("Curr user") == 10.0
    await cs.close()


async def test_phase_readings_do_not_go_stale_or_overwrite_each_other(hass):
    fake = FakeApi()
    fake.states = [
        _state(meter=_meter([{"socketPhase": "L1", "current": 8000, "voltage": 231}])),
        _state(meter=_meter([{"socketPhase": "L2", "current": 5000, "voltage": 230}])),
        _state(meter=_meter([{"socketPhase": "L2", "current": 5000, "voltage": 230},
                             {"current": 9000, "voltage": 229}])),
        _state(meter=_meter([{"current": 7000, "voltage": 228}, {"current": 9000, "voltage": 229}])),
        _state(),  # no meter in the answer
    ]
    cs = _station(hass, fake)
    readings = []
    for _ in range(5):
        await cs.coordinator.async_refresh()
        readings.append([cs.get_value(key) for key in ("I1", "I2", "I3", "U1", "U2")])
    assert readings == [
        [8.0, None, None, 231, None],
        [None, 5.0, None, None, 230],  # L1 is gone, not still 8 A
        [None, 5.0, None, None, 230],  # the line without a name is not guessed onto a phase
        [7.0, 9.0, None, 228, 229],  # no line is named: by position
        [None, None, None, None, None],
    ]
    await cs.close()


async def test_unknown_hardware_limit_leaves_the_number_usable(hass):
    from custom_components.keba_kecontact_p40 import number as number_platform

    fake = FakeApi()
    fake.states = [_state(max_current=None)]
    cs = _station(hass, fake)
    cs._device_info = api.P40DeviceInfo(device_id="1")
    await cs.coordinator.async_refresh()
    assert cs.coordinator.last_update_success
    assert (cs.get_value("Curr HW"), cs.get_value("Max curr %")) == (None, None)
    numbers = []  # the number as the integration itself sets it up
    await number_platform.async_setup_entry(
        hass, SimpleNamespace(runtime_data=cs), lambda entities, update=False: numbers.extend(entities)
    )
    await numbers[0].async_update()
    assert (numbers[0].native_max_value, numbers[0].native_value) == (32, 16.0)
    await numbers[1].async_update()  # the same limit as a power: 3 phases of 230 V
    assert (numbers[1].native_max_value, numbers[1].native_value) == (22.1, 11.0)  # 22.08
    await cs.close()


@pytest.mark.parametrize(
    ("phase_used", "voltage", "limit", "per_ampere", "power", "asked", "written"),
    [
        # 16 A are 11.04 kW, shown as 11.0: what it shows comes back as 16 A, not 15
        ("L1_L2_L3", "230", "16000", 0.69, 11.0, 11.0, 16000),
        ("L1_L2_L3", "230", "16000", 0.69, 11.0, 4.1, 6000),  # 6 A are 4.14 kW: not 5 A
        ("L1_L2_L3", "230", "16000", 0.69, 11.0, 10.9, 15000),  # the amperes that stay within
        ("L1_L2_L3", "230", "16000", 0.69, 11.0, 4.8, 7000),  # 7 A are 4.83 kW
        ("L1_L2_L3", "230", "16000", 0.69, 11.0, 4.7, 6000),
        ("L2", "230", "10000", 0.23, 2.3, 3.7, 16000),  # a car on one phase: 3.68 kW
        ("L2", "230", "10000", 0.23, 2.3, 3.4, 14000),  # not 15 A: 3.45 kW would show as 3.5
        ("L2", "230", "10000", 0.23, 2.3, 2.76, 12000),  # exact powers, as up to 5.5.0 ...
        ("L2", "230", "10000", 0.23, 2.3, 1.38, 6000),  # ... also the old lower bound
        ("L2", "230", "10000", 0.23, 2.3, 1.3, 6000),  # the range's lower end: 6 A
        ("L1_L2_L3", "230", "16000", 0.69, 11.0, 11.04, 16000),  # ... and the old upper one
        ("L1_L2_L3", "230", "16000", 0.69, 11.0, 11.1, 16000),  # the upper end: no 17th ampere
        ("", "230", "16000", 0.69, 11.0, 6.9, 10000),  # before a car says: all the wallbox has
        ("L1_L2_L3", "228", "16000", 0.684, 10.9, 4.1, 6000),  # the lowest it offers: 6 A
        ("L1_L2_L3", "228", "16000", 0.684, 10.9, 10.9, 16000),  # the highest: 16 A
        ("L1_L2_L3", None, "16000", None, None, 11.0, None),  # no voltage: no guess
    ],
)
async def test_power_limit_is_the_current_limit_reckoned_as_the_app_does(
    hass, phase_used, voltage, limit, per_ampere, power, asked, written
):
    from custom_components.keba_kecontact_p40 import number as number_platform

    fake = FakeApi()
    fake.limit, fake.voltage = limit, voltage
    fake.states = [_state(phase_used=phase_used)] * 2
    cs = _station(hass, fake)
    cs._device_info = api.P40DeviceInfo(device_id="1")
    await cs.coordinator.async_refresh()
    assert (cs.get_value("kW per A"), cs.get_value("Power limit")) == (per_ampere, power)
    numbers = []
    await number_platform.async_setup_entry(
        hass, SimpleNamespace(runtime_data=cs), lambda entities, update=False: numbers.extend(entities)
    )
    await numbers[1].async_update()
    if written is None:
        assert numbers[1].native_value is None
        with pytest.raises(HomeAssistantError):
            await numbers[1].async_set_native_value(asked)
        assert fake.commands == []
    else:
        # one decimal place; the range is 6 A to the wallbox's own 16 A, in tenths that
        # keep the exact powers of both in range (Home Assistant refuses values outside)
        low, high = numbers[1].native_min_value, numbers[1].native_max_value
        assert numbers[1].native_step == 0.1
        assert (low, high) == (round(low, 1), round(high, 1))
        assert 6 * per_ampere - 0.1 < low <= 6 * per_ampere + 1e-9
        assert 16 * per_ampere - 1e-9 <= high < 16 * per_ampere + 0.1
        assert low <= asked <= high
        await numbers[1].async_set_native_value(asked)
        assert fake.commands == [([{"key": "max_available_current", "value": written}],)]
    await cs.close()


async def test_every_power_the_number_shows_sets_the_amperes_it_stands_for(hass):
    cs = _station(hass, FakeApi())
    cs.set_current_max_permanent = AsyncMock()
    async def amperes_for(power):
        cs.set_current_max_permanent.reset_mock()
        await cs.set_power_max_permanent(power)
        cs.set_current_max_permanent.assert_awaited_once()  # each request is a write
        return cs.set_current_max_permanent.call_args.args[0]

    for per_ampere in (0.23, 0.46, 0.69, 0.684, 0.72):  # one to three phases, 228 to 240 V
        cs._state_cache["kW per A"] = per_ampere
        for amperes in range(6, 33):
            exact = round(amperes * per_ampere, 3)  # what the number showed up to 5.5.0
            assert await amperes_for(round(exact, 1)) == amperes, per_ampere
            assert await amperes_for(exact) == amperes, per_ampere
            # the tenth above the wallbox's own limit, the range's upper end: not one more
            assert await amperes_for(station.math.ceil(exact * 10) / 10) == amperes
        # any tenth: what is then shown is never more than what was entered
        for tenths in range(int(6 * per_ampere * 10) + 1, int(32 * per_ampere * 10)):
            shown = round(await amperes_for(tenths / 10) * per_ampere, 1)
            assert shown <= tenths / 10 or shown == round(6 * per_ampere, 1), (per_ampere, tenths)
    await cs.close()


async def test_power_limit_guesses_neither_the_phases_nor_a_higher_ceiling(hass):
    from custom_components.keba_kecontact_p40 import number as number_platform

    fake = FakeApi()
    # a 16 A wallbox; then one poll without its limit; then one without any word on phases
    fake.states = [_state(), _state(max_current=None), _state(max_phases=None)]
    cs = _station(hass, fake)
    cs._device_info = api.P40DeviceInfo(device_id="1")
    numbers = []
    await number_platform.async_setup_entry(
        hass, SimpleNamespace(runtime_data=cs), lambda entities, update=False: numbers.extend(entities)
    )
    power = numbers[1]
    seen = []
    for _ in range(3):
        await cs.coordinator.async_refresh()
        await power.async_update()
        seen.append((power.native_max_value, power.native_value))
    assert seen == [(11.1, 11.0), (11.1, 11.0), (11.1, None)]  # never 22.1 (32 A)
    with pytest.raises(HomeAssistantError):
        await power.async_set_native_value(11.0)
    assert fake.commands == []
    await cs.close()


async def test_the_two_limits_show_the_same_setting_after_either_is_changed(hass):
    from custom_components.keba_kecontact_p40 import number as number_platform
    from homeassistant.const import EntityCategory

    fake = FakeApi()
    fake.states = [_state(phase_used="L1_L2_L3")] * 3

    async def write(configs):  # a wallbox that keeps what it is told
        fake.limit = str(configs[0]["value"])
        return True

    fake.set_load_management_config = write
    cs = _station(hass, fake)
    cs._device_info = api.P40DeviceInfo(device_id="1")
    numbers = []
    await number_platform.async_setup_entry(
        hass, SimpleNamespace(runtime_data=cs), lambda entities, update=False: numbers.extend(entities)
    )
    current, power = numbers
    # an action on the wallbox as a device reaches the power only (config entities are
    # left out of device targets), so one value never goes to both
    assert (current.entity_category, power.entity_category) == (EntityCategory.CONFIG, None)

    async def shown():
        await current.async_update()
        await power.async_update()
        return current.native_value, power.native_value

    await cs.coordinator.async_refresh()
    assert await shown() == (16.0, 11.0)
    await power.async_set_native_value(6.9)
    assert await shown() == (10.0, 6.9)
    await current.async_set_native_value(8)
    assert await shown() == (8.0, 5.5)
    await cs.close()


async def test_in_service_is_a_state_of_its_own_and_the_switch_sets_it(hass):
    from custom_components.keba_kecontact_p40 import switch as switch_platform

    fake = FakeApi()
    fake.states = [_state(s) for s in ("UNAVAILABLE", "CHARGING", "UNRECOVERABLE_ERROR")] + [_state()] * 3
    cs = _station(hass, fake)
    cs._device_info = api.P40DeviceInfo(device_id="1")
    switches = []
    await switch_platform.async_setup_entry(
        hass, SimpleNamespace(runtime_data=cs), lambda entities, update=False: switches.extend(entities)
    )
    seen = []
    for _ in range(3):
        await cs.coordinator.async_refresh()
        await switches[0].async_update()
        seen.append((switches[0].is_on, cs.get_value("State_details")))
    # "unavailable" would read as "cannot be reached" in Home Assistant
    assert seen == [(False, "out of service"), (True, "charging"), (None, "error")]
    await switches[0].async_turn_off()
    await switches[0].async_turn_on()
    assert fake.commands == [("1", False), ("1", True)]
    fake.commands_ok = False
    with pytest.raises(HomeAssistantError):
        await switches[0].async_turn_off()
    await cs.close()


async def test_change_availability_sends_the_state_and_takes_the_wallbox_as_a_yes(aioclient_mock):
    client = _client(aioclient_mock)
    path = "/v2/wallboxes/1/change-availability"
    aioclient_mock.post(BASE + path, json={"serialNumber": "1", "state": "UNAVAILABLE"})
    assert await client.change_availability("1", False) is True
    assert _calls(aioclient_mock, "POST", path)[0][2] == {"available": False}
    aioclient_mock.clear_requests()
    aioclient_mock.post(BASE + path, status=400, json={"acceptStatus": "REJECTED"})
    assert await client.change_availability("1", True) is False
    await client._session.close()


async def test_start_and_stop_buttons_send_what_the_lock_sent(hass):
    from custom_components.keba_kecontact_p40 import button as button_platform

    fake = FakeApi()
    fake.states = [_state()] * 3
    cs = _station(hass, fake)
    cs._device_info = api.P40DeviceInfo(device_id="1")
    buttons = []
    await button_platform.async_setup_entry(
        hass,
        SimpleNamespace(runtime_data=cs, options={"rfid": "0a1b2c3d"}),
        lambda entities, update=False: buttons.extend(entities),
    )
    by_key = {button.entity_description.key: button for button in buttons}
    sent = []  # by name: stop and socket unlock take the same arguments
    for name in ("start_charging", "stop_charging", "unlock_socket", "change_availability"):
        async def record(*args, name=name):
            sent.append((name, *args))
            return True

        setattr(fake, name, record)
    await by_key["start_charging"].async_press()  # with the tag the owner stored
    await by_key["stop_charging"].async_press()
    assert sent == [("start_charging", "1", "0a1b2c3d"), ("stop_charging", "1")]
    await cs.close()


async def test_the_lock_and_the_current_limit_stay_for_setups_that_have_them_and_are_off_in_new_ones(
    hass, enable_custom_integrations
):
    had_it = MockConfigEntry(domain=DOMAIN, unique_id="1", data={"host": "wb"})
    new = MockConfigEntry(domain=DOMAIN, unique_id="2", data={"host": "wb2"})
    had_it.add_to_hass(hass)
    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create("lock", DOMAIN, f"{DOMAIN}-1-Authreq", config_entry=had_it)
    ent_reg.async_get_or_create("number", DOMAIN, f"{DOMAIN}-1-Curr user", config_entry=had_it)
    with patch(f"{PKG}.P40ApiClient", SetupApi):
        assert await hass.config_entries.async_setup(had_it.entry_id)
        await hass.async_block_till_done()
        assert await hass.config_entries.async_unload(had_it.entry_id)
        new.add_to_hass(hass)
        with patch.object(SetupApi, "serial", "2"):
            assert await hass.config_entries.async_setup(new.entry_id)
            await hass.async_block_till_done()
            assert await hass.config_entries.async_unload(new.entry_id)
    off = er.RegistryEntryDisabler.INTEGRATION
    for domain, key in (("lock", "Authreq"), ("number", "Curr user")):
        disabled = {
            e.unique_id: e.disabled_by
            for e in ent_reg.entities.values()
            if e.domain == domain and e.unique_id.endswith(f"-{key}")
        }
        assert disabled == {f"{DOMAIN}-1-{key}": None, f"{DOMAIN}-2-{key}": off}
    # what replaces it is there in both
    for serial in ("1", "2"):
        for domain, key in (("button", "start_charging"), ("button", "stop_charging"),
                            ("switch", "In service"), ("number", "Power limit")):
            entity_id = ent_reg.async_get_entity_id(domain, DOMAIN, f"{DOMAIN}-{serial}-{key}")
            assert ent_reg.async_get(entity_id).disabled_by is None  # and switched on


OFFER = {
    "location": "https://example.invalid/firmware-updates/KC-P40-SW-V1.6.0_785c5108.raucb",
    "retrieveDate": 1798780880488, "installDate": 1798780880488, "checkDate": 1798780871799,
    "retries": 10, "retryInterval": 30, "signingCertificate": "CERT", "signature": "SIG",
    "description": "Various improvements and bug fixes.",
}


@pytest.mark.parametrize(
    ("status", "answer", "expected"),
    [
        (200, OFFER, OFFER),
        (204, None, {}),  # nothing newer
        (200, {"acceptStatus": "FAILED", "msg": "Not initialized!"}, None),  # no offer: failed
        (200, {}, None),  # only 204 says "nothing newer"
        (503, {"acceptStatus": "FAILED"}, None),
    ],
)
async def test_update_check_tells_no_update_from_a_check_that_failed(
    aioclient_mock, status, answer, expected
):
    client = _client(aioclient_mock)
    path = "/v2/updates/portal/check"
    aioclient_mock.post(BASE + path, status=status, json=answer)
    assert await client.check_update("de") == expected
    assert _calls(aioclient_mock, "POST", path)[0][2] == {"language": "de"}
    await client._session.close()


async def test_update_request_sends_the_offer_as_the_app_does(aioclient_mock):
    client = _client(aioclient_mock)
    aioclient_mock.post(BASE + "/v2/updates/request", json={"acceptStatus": "ACCEPTED"})
    assert await client.request_update(OFFER | {"version": None}) is True
    (call,) = _calls(aioclient_mock, "POST", "/v2/updates/request")
    # without the dates: the wallbox starts at once
    assert call[2] == {k: v for k, v in OFFER.items() if k not in ("retrieveDate", "installDate")}
    aioclient_mock.clear_requests()
    aioclient_mock.post(BASE + "/v2/updates/request", json={"acceptStatus": "REJECTED"})
    assert await client.request_update(OFFER) is False
    await client._session.close()


@pytest.mark.parametrize(
    ("offer", "expected"),
    [
        (None, None),  # no check has answered
        ({}, "1.5.4"),  # nothing newer: the installed one
        (OFFER, "1.6.0"),
        (OFFER | {"version": "1.7.0.beta.2"}, "1.7.0.beta.2"),
        ({"location": "https://example.invalid/new.raucb"}, "new.raucb"),  # still "newer"
    ],
)
def test_offered_version_comes_from_the_file_name_of_the_offer(offer, expected):
    assert station.offered_version(offer, "1.5.4") == expected


async def _firmware(hass, fake):
    from custom_components.keba_kecontact_p40 import update as update_platform

    cs = _station(hass, fake)
    cs._device_info = api.P40DeviceInfo(device_id="1")
    entities = []
    await update_platform.async_setup_entry(
        hass, SimpleNamespace(runtime_data=cs), lambda found, update=False: entities.extend(found)
    )
    cs.check_updates = True  # as the enabled entity sets it
    return cs, entities[0]


async def test_the_portal_is_only_asked_while_the_firmware_entity_is_enabled(hass):
    fake = FakeApi()
    fake.states = [_state()] * 3
    cs, firmware = await _firmware(hass, fake)
    cs.check_updates = False
    await firmware.async_added_to_hass()
    assert cs.check_updates is True
    await firmware.async_will_remove_from_hass()  # disabled or removed
    assert cs.check_updates is False
    cs._next_update_check = 0.0
    await cs.coordinator.async_refresh()
    assert fake.commands == []
    cs.check_updates = True
    read_version = fake.package_version

    async def disabled_meanwhile():  # in the entity's settings, while the check is under way
        cs.check_updates = False
        return await read_version()

    fake.package_version = disabled_meanwhile
    await cs.coordinator.async_refresh()
    assert fake.commands == []
    fake.package_version, cs.check_updates = read_version, True
    await cs.coordinator.async_refresh()
    assert fake.commands == [("check", "en")]
    await cs.close()


async def test_an_update_under_way_is_followed_and_not_requested_a_second_time(hass):
    # started before Home Assistant restarted, or in the KEBA app
    fake = FakeApi()
    fake.states = [_state()] * 4
    fake.offer = OFFER
    fake.update_states = [{"updateProcessStatus": "DOWNLOADING", "firmwareDownloadPercent": 10}] * 2
    cs, firmware = await _firmware(hass, fake)
    with pytest.raises(HomeAssistantError, match="already installing"):
        await firmware.async_install(None, False)
    assert fake.commands == []
    cs._next_update_check = 0.0
    await cs.coordinator.async_refresh()
    await firmware.async_update()
    assert (firmware.in_progress, firmware.update_percentage) == (True, 10)
    assert cs._update_watch_until
    cs._update_watch_until = 0.0
    fake.update_states = [None]  # it does not say
    with pytest.raises(HomeAssistantError, match="did not say"):
        await firmware.async_install(None, False)
    assert fake.commands == [("check", "en")]  # the daily one: nothing was requested
    await cs.close()


async def test_two_installs_at_once_request_one_update(hass):
    fake = FakeApi()
    fake.states = [_state()] * 4
    fake.offer = OFFER
    cs, firmware = await _firmware(hass, fake)
    results = await asyncio.gather(
        firmware.async_install(None, False), firmware.async_install(None, False),
        return_exceptions=True,
    )
    assert [type(r) for r in results] == [type(None), HomeAssistantError]
    assert [c[0] for c in fake.commands] == ["check", "install"]
    await cs.close()


async def test_a_status_read_that_fails_does_not_end_the_watch(hass):
    fake = FakeApi()
    fake.states = [_state()] * 4
    fake.offer = OFFER
    fake.update_states = [
        {"updateProcessStatus": "INSTALLED"},  # before the request
        {"updateProcessStatus": "INSTALLED"},  # right after it: still the update before
        None,
        {"updateProcessStatus": "DOWNLOADING", "firmwareDownloadPercent": 5},
    ]
    cs, firmware = await _firmware(hass, fake)
    await firmware.async_install(None, False)
    cs._update_watch_until -= station.UPDATE_GRACE  # a minute later
    await cs.coordinator.async_refresh()  # the read fails: the kept status ends nothing
    assert cs._update_watch_until
    await cs.coordinator.async_refresh()
    await firmware.async_update()
    assert firmware.in_progress is True
    await cs.close()


async def test_update_is_checked_once_a_day_and_a_failed_check_keeps_the_last_answer(hass):
    fake = FakeApi()
    fake.states = [_state()] * 6
    fake.offer = OFFER | {"description": "x" * 300}
    cs, firmware = await _firmware(hass, fake)

    async def shown():
        await cs.coordinator.async_refresh()
        await firmware.async_update()
        return firmware.installed_version, firmware.latest_version, firmware.state

    # the poll that sets up reads what is installed from the wallbox; the portal is not asked
    assert await shown() == ("1.5.4", None, None)
    assert fake.commands == []
    cs._next_update_check = 0.0
    assert await shown() == ("1.5.4", "1.6.0", "on")
    assert len(firmware.release_summary) == 255
    assert fake.commands == [("check", "en")]
    assert await shown() == ("1.5.4", "1.6.0", "on") and len(fake.commands) == 1  # not per poll
    assert cs._next_update_check - station.time.monotonic() > station.UPDATE_CHECK - 60
    fake.offer = fake.package = None  # the wallbox is offline
    cs._next_update_check = 0.0
    assert await shown() == ("1.5.4", "1.6.0", "on")
    # sooner than in a day, and not with every poll
    retry_in = cs._next_update_check - station.time.monotonic()
    assert station.UPDATE_RETRY - 60 < retry_in <= station.UPDATE_RETRY
    assert await shown() == ("1.5.4", "1.6.0", "on") and len(fake.commands) == 2
    fake.offer, fake.package = {}, "1.6.0"
    cs._next_update_check = 0.0
    assert await shown() == ("1.6.0", "1.6.0", "off")
    await cs.close()


async def test_install_requests_the_fresh_offer_and_follows_it_until_the_wallbox_is_done(hass):
    fake = FakeApi()
    fake.states = [_state()] * 8
    fake.offer = OFFER
    # before and right after the request it still reports the update before
    fake.update_states = [
        {"updateProcessStatus": "INSTALLED"},
        {"updateProcessStatus": "INSTALLED"},
        {"updateProcessStatus": "DOWNLOADING", "firmwareDownloadPercent": 40},
        None,  # a status read that fails
        {"updateProcessStatus": "INSTALLING", "firmwareDownloadPercent": 100},
        {"updateProcessStatus": "INSTALLED"},
    ]
    cs, firmware = await _firmware(hass, fake)

    async def shown(refresh=True):
        if refresh:
            await cs.coordinator.async_refresh()
        await firmware.async_update()
        return firmware.in_progress, firmware.update_percentage

    await firmware.async_install(None, False)
    assert fake.commands == [("check", "en"), ("install", OFFER)]
    assert await shown(refresh=False) == (False, None)
    with pytest.raises(HomeAssistantError, match="already installing"):
        await firmware.async_install(None, False)  # not requested twice
    assert len(fake.commands) == 2
    assert await shown() == (True, 40)
    assert await shown() == (True, 40)
    assert await shown() == (True, None)  # installing: no download percentage
    fake.package, fake.rest_api, fake.offer = "1.6.0", "2.6.0", {}
    assert await shown() == (False, None)
    assert (firmware.installed_version, firmware.state) == ("1.6.0", "off")  # read in that poll
    assert cs._update_watch_until == 0.0 and fake.update_states == []
    reads = fake.status_reads
    await shown()
    assert fake.status_reads == reads  # the watch is over: no more status reads
    # the new package brought a new REST API, and no poll failed in between
    assert cs.get_value("REST API version") == "2.6.0"
    await cs.close()


@pytest.mark.parametrize(
    ("seen", "before"),
    [
        # the wallbox left before it reported any progress: still the update of before
        ([], (True, False, None, 15)),
        ([{"updateProcessStatus": "DOWNLOADING", "firmwareDownloadPercent": 40}], (True, True, 40, 15)),
        ([{"updateProcessStatus": "INSTALLING", "firmwareDownloadPercent": 100}], (True, True, None, 15)),
    ],
)
async def test_an_update_stays_in_progress_while_the_wallbox_restarts(hass, seen, before):
    fake = FakeApi()
    # the install's own question and its refresh, a poll, two without an answer, back again
    fake.states = [_state(), _state(), _state(), None, None, _state(), _state()]
    fake.offer = OFFER
    fake.update_states = [{"updateProcessStatus": "INSTALLED"}] * (3 - len(seen)) + seen
    cs, firmware = await _firmware(hass, fake)

    async def shown():
        await cs.coordinator.async_refresh()
        await firmware.async_update()
        wait = cs.coordinator.update_interval.total_seconds()
        return firmware.available, firmware.in_progress, firmware.update_percentage, wait

    await firmware.async_install(None, False)
    assert await shown() == before
    # away: the update is in progress, how far is not known, and asked again without the backoff
    assert await shown() == (True, True, None, 15)
    assert await shown() == (True, True, None, 15)
    assert not cs.coordinator.last_update_success
    cs._update_watch_until -= station.UPDATE_GRACE  # a restart takes longer than that
    fake.package, fake.offer = "1.6.0", {}
    assert await shown() == (True, False, None, 15)  # back: it reports the update installed
    assert (firmware.installed_version, firmware.state) == ("1.6.0", "off")
    assert cs._update_watch_until == 0.0
    await cs.close()


async def test_a_wallbox_that_stays_away_after_an_update_is_away_and_not_updating(hass):
    fake = FakeApi()
    fake.states = [_state(), _state(), None, None, None, _state()]
    fake.offer = OFFER
    cs, firmware = await _firmware(hass, fake)
    heard = MagicMock()
    cs.add_callback(heard)

    async def shown():
        await cs.coordinator.async_refresh()
        await firmware.async_update()
        return firmware.available, cs.coordinator.update_interval.total_seconds()

    await firmware.async_install(None, False)
    assert await shown() == (True, 15)
    cs._update_watch_until = time.monotonic() - 1  # the hour KEBA gives an update is over
    heard.reset_mock()
    assert await shown() == (False, 30)  # unavailable like everything else, and backing off
    heard.assert_called_once()  # told, though the poll before had failed as well
    assert cs._update_watch_until == 0.0
    assert await shown() == (False, 60)
    heard.assert_called_once()
    fake.package, fake.offer = "1.6.0", {}
    assert await shown() == (True, 15)
    await firmware.async_update()
    assert (firmware.in_progress, firmware.installed_version) == (False, "1.6.0")
    await cs.close()


# rejected when it asks for the state, or only at the check that follows the update's end
@pytest.mark.parametrize("state_read", [api.P40AuthError("rejected"), None])
async def test_an_update_is_not_shown_in_progress_once_the_wallbox_rejects_the_login(
    hass, state_read
):
    fake = FakeApi()
    fake.states = [_state(), _state(), None, state_read or _state()]
    fake.offer = OFFER
    cs, firmware = await _firmware(hass, fake)
    heard = MagicMock()
    cs.add_callback(heard)
    await firmware.async_install(None, False)
    await cs.coordinator.async_refresh()
    assert firmware.available  # away: the restart
    if not state_read:
        cs._update_watch_until -= station.UPDATE_GRACE  # back, and the update has ended
        fake.check_update = AsyncMock(side_effect=api.P40AuthError("rejected"))
    heard.reset_mock()
    with pytest.raises(ConfigEntryAuthFailed):  # asks for the password: no further poll follows
        await cs._async_update_data()
    heard.assert_called_once()  # told, though the poll before had failed as well
    assert not firmware.available and cs._update_watch_until == 0.0
    await cs.close()


async def test_the_device_entry_names_the_model_in_words_and_keeps_the_key_as_its_id(hass):
    from custom_components.keba_kecontact_p40 import update as update_platform

    cs = _station(hass, FakeApi())
    cs._device_info = api.P40DeviceInfo(
        device_id="1", model=KEY, hw_version="07", mac_addresses=("00:60:b5:00:00:01",)
    )
    entities = []
    await update_platform.async_setup_entry(
        hass, SimpleNamespace(runtime_data=cs), lambda found, update=False: entities.extend(found)
    )
    info = entities[0].device_info
    assert (info.name, info.model, info.model_id) == (
        "KEBA P40", "KeContact P40 Black (11kW-3phase | cable 6m | BLE-WLAN | RFID | MID)", KEY,
    )
    assert (info.serial_number, info.hw_version) == ("1", "07")
    assert info.connections == {(dr.CONNECTION_NETWORK_MAC, "00:60:b5:00:00:01")}
    await cs.close()


@pytest.mark.parametrize(
    ("status", "version", "warned"),
    [("INSTALLED", "1.6.0", False), ("DOWNLOAD_FAILED", "1.5.4", True)],
)
async def test_an_update_whose_progress_was_never_seen_is_still_found_ended(
    hass, caplog, status, version, warned
):
    fake = FakeApi()
    fake.states = [_state()] * 5
    fake.offer = OFFER
    fake.update_states = [{"updateProcessStatus": status}] * 4
    cs, firmware = await _firmware(hass, fake)
    await firmware.async_install(None, False)
    await cs.coordinator.async_refresh()
    assert cs._update_watch_until and fake.package == "1.5.4"  # may be the update before
    fake.package = version
    cs._update_watch_until -= station.UPDATE_GRACE  # a minute later: this is ours
    await cs.coordinator.async_refresh()
    await firmware.async_update()
    assert cs._update_watch_until == 0.0 and firmware.installed_version == version
    assert ("ended as DOWNLOAD_FAILED" in caplog.text) is warned
    await cs.close()


async def test_install_is_refused_in_a_session_without_an_offer_and_by_the_wallbox(hass):
    fake = FakeApi()
    # the poll saw no session; what counts is what the wallbox says right before the request,
    # after the portal has answered: a session that started since, no word on it, no answer
    # ... and anything in that field that is not a plain yes or no
    not_said = [None, 0, "", [], {}, 1, "false"]
    fake.states = (
        [_state(), _state("CHARGING", session_active=True)]
        + [_state(session_active=value) for value in not_said]
        + [None]
        + [_state()] * 8
    )
    fake.offer = OFFER
    cs, firmware = await _firmware(hass, fake)
    cs._next_update_check = 0.0
    await cs.coordinator.async_refresh()
    fake.commands.clear()
    refusals = ["is open, and the update restarts"] + ["did not say"] * (len(not_said) + 1)
    for refusal in refusals:
        with pytest.raises(HomeAssistantError, match=refusal):
            await firmware.async_install(None, False)
    assert [c[0] for c in fake.commands] == ["check"] * len(refusals)  # no update requested
    fake.commands.clear()
    fake.offer = None
    with pytest.raises(HomeAssistantError, match="could not ask"):
        await firmware.async_install(None, False)
    await firmware.async_update()
    assert firmware.state == "on"  # a check that failed withdraws nothing
    fake.offer = {}
    with pytest.raises(HomeAssistantError, match="offers no update"):
        await firmware.async_install(None, False)
    await firmware.async_update()
    assert (firmware.state, firmware.release_summary) == ("off", None)  # withdrawn: not shown
    assert [c[0] for c in fake.commands] == ["check", "check"]
    fake.offer, fake.commands_ok = OFFER, False
    with pytest.raises(HomeAssistantError, match="did not accept"):
        await firmware.async_install(None, False)
    assert [c[0] for c in fake.commands] == ["check", "check", "check", "install"]
    assert cs._update_watch_until == 0.0  # nothing to follow
    await cs.close()


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ({"configs": [{"key": "application_version_package", "value": "1.5.4"}]}, "1.5.4"),
        ({"configs": [{"key": "another", "value": "9"}]}, None),
        ({"configs": [{"key": "application_version_package", "value": True}]}, None),
        ({"configs": [{"key": "application_version_package", "value": " "}]}, None),
        ({"configs": "no list"}, None),
        ([], None),
    ],
)
async def test_package_version_is_read_from_the_config_answer(aioclient_mock, answer, expected):
    client = _client(aioclient_mock)
    aioclient_mock.get(BASE + "/v2/configs/system/application_version_package", json=answer)
    assert await client.package_version() == expected
    await client._session.close()


@pytest.mark.parametrize(
    ("raw", "state", "name", "details"),
    [
        (None, "IDLE", "No error", {}),  # the wallbox sends no code while it is healthy
        ("0", "CHARGING", "No error", {}),
        (None, "UNRECOVERABLE_ERROR", "Unknown error", {}),  # an error state without a code
        ("0", "DEGRADED", "Unknown error", {}),  # "has some error", says KEBA's description
        (
            "855638018", "UNRECOVERABLE_ERROR", "Ground failure",
            {"code": 855638018, "hex": "0x33000002", "location": "safety",
             "severity": "critical", "remedy": "Contact support"},
        ),
        (
            "0x12000004", "RECOVER_FROM_ERROR", "High temperature",
            {"code": 301989892, "hex": "0x12000004", "location": "base I/O",
             "severity": "system", "remedy": "Restart the wallbox"},
        ),
        (553648130, "IDLE", "Power meter failure",
         {"code": 553648130, "hex": "0x21000002", "location": "metering",
          "severity": "normal", "remedy": "Unplug the cable"}),
        # the layout fits, KEBA's table does not name it: the details are still true
        ("570425351", "IDLE", "Unknown error",
         {"code": 570425351, "hex": "0x22000007", "location": "metering",
          "severity": "system", "remedy": "Restart the wallbox"}),
        ("1140850689", "IDLE", "Unknown error", {"code": 1140850689}),  # location 4
        ("855703554", "IDLE", "Unknown error", {"code": 855703554}),  # reserved digits set
        ("17", "IDLE", "Unknown error", {"code": 17}),
        ("-5", "IDLE", "Unknown error", {"code": -5}),
        ("E-Stop", "IDLE", "Unknown error", {"code": "E-Stop"}),
    ],
)
def test_error_code_is_named_by_kebas_table_and_nothing_is_guessed(raw, state, name, details):
    assert station.decode_error(raw, state) == (name, details)


async def test_error_and_firmware_sensors_show_what_the_wallbox_reports(hass):
    from custom_components.keba_kecontact_p40 import sensor as sensor_platform

    fake = FakeApi()
    fake.states = [
        _state(firmware_version="5.0.3", firmware_version_metering="1.2.2",
               firmware_version_safety="3.1.3"),
        _state("UNRECOVERABLE_ERROR", error_code="855638018"),
    ]
    cs = _station(hass, fake)
    cs._device_info = api.P40DeviceInfo(device_id="1", sw_version="2.5.1")
    entities = []
    await sensor_platform.async_setup_entry(
        hass, SimpleNamespace(runtime_data=cs), lambda found, update=False: entities.extend(found)
    )
    by_name = {e.entity_description.name: e for e in entities}

    async def shown(*names):
        await cs.coordinator.async_refresh()
        for name in names:
            await by_name[name].async_update()
        return [by_name[name].native_value for name in names]

    assert await shown(
        "Error", "Base I/O firmware", "Metering firmware", "Safety firmware", "REST API version"
    ) == ["No error", "5.0.3", "1.2.2", "3.1.3", "2.5.1"]
    assert by_name["Error"].extra_state_attributes == {}
    assert by_name["Base I/O firmware"].entity_description.key == "Firmware Version"  # same entity
    assert await shown("Error", "Error Code") == ["Ground failure", "855638018"]
    assert by_name["Error"].extra_state_attributes["remedy"] == "Contact support"
    await cs.close()


async def test_device_firmware_follows_the_package_after_the_wallbox_was_away(hass):
    fake = FakeApi()
    fake.states = [_state(), _state(), None, _state(), _state(), None] + [_state()] * 4
    cs = _station(hass, fake)
    cs._device_info = api.P40DeviceInfo(device_id="1", sw_version="2.5.1")
    registry = dr.async_get(hass)
    device = registry.async_get_or_create(
        config_entry_id=cs.coordinator.config_entry.entry_id,
        identifiers={(DOMAIN, "1")},
        sw_version="2.5.1",  # what versions up to 5.5.0 wrote there: the REST API's
    )

    async def after(polls):
        for _ in range(polls):
            await cs.coordinator.async_refresh()
        return registry.async_get(device.id).sw_version, fake.package_reads

    assert await after(2) == ("1.5.4", 1)  # read once, not with every poll
    fake.package, fake.rest_api = "1.6.0", "2.6.0"  # updated from the KEBA app: it restarts
    assert await after(1) == ("1.5.4", 1)
    assert await after(2) == ("1.6.0", 2)
    assert cs.get_value("REST API version") == "2.6.0"
    fake.package = None  # it does not say: the last answer stays
    assert await after(3) == ("1.6.0", 3)
    # it is asked again in an hour, not with every poll
    wait = cs._versions_due - station.time.monotonic()
    assert station.UPDATE_RETRY - 60 < wait <= station.UPDATE_RETRY
    fake.package, cs._versions_due = "1.6.1", 0.0  # the hour is over
    assert await after(2) == ("1.6.1", 4)
    await cs.close()


@pytest.mark.parametrize(
    ("reason", "text"),
    [
        ("UNPLUG_EV", "Car unplugged"),
        ("SOCKET_FW_UPDATE", "Firmware update"),
        ("USER_TERMINATED_SMARTHOME", "Stopped by a smart home command"),
        ("SOME_NEW_REASON", "Some new reason"),  # not in the list: its own words
        (None, None),
        ("", None),
        (7, None),
    ],
)
def test_session_end_reason_reads_in_plain_words(reason, text):
    assert station.end_reason_text(reason) == text


def test_only_what_one_watches_while_charging_is_outside_diagnostics():
    from custom_components.keba_kecontact_p40 import binary_sensor, sensor
    from homeassistant.const import EntityCategory

    def plain(descriptions):  # every other one is diagnostic: no third category
        assert {d.entity_category for d in descriptions} == {None, EntityCategory.DIAGNOSTIC}
        return {d.key for d in descriptions if d.entity_category is None}

    assert plain(sensor.SENSOR_TYPES + sensor.P40_SENSOR_TYPES) == {
        "State_details", "P", "E pres", "E total", "Curr offered",
    }
    assert plain(binary_sensor.SENSOR_TYPES + binary_sensor.P40_BINARY_SENSOR_TYPES) == {
        "Plug_EV", "State_on", "Session Active",
    }


def test_lmgmt_value_reads_the_answer_of_the_wallbox():
    answer = {"configs": [{"key": "min_default_current", "value": "8000"},
                          {"key": "max_available_current", "value": "16000"}]}
    assert station.lmgmt_value(answer, "max_available_current") == 16000
    assert station.lmgmt_value({"configs": [{"key": "max_available_current", "value": 10000}]},
                               "max_available_current") == 10000
    for odd in (None, [], {}, {"configs": None}, {"data": 16000},
                {"configs": [{"key": "max_available_current", "value": "n/a"}]}):
        assert station.lmgmt_value(odd, "max_available_current") is None


async def test_number_shows_the_limit_and_null_readings_do_not_fail_the_poll(hass):
    fake = FakeApi()
    lines = [{"socketPhase": "L2", "current": 5000, "voltage": 230},
             {"socketPhase": "L3", "current": None, "voltage": None}]
    fake.states = [_state(meter=_meter(lines, offered=8000))]
    cs = _station(hass, fake)
    await cs.coordinator.async_refresh()
    assert cs.coordinator.last_update_success
    assert (cs.get_value("Curr user"), cs.get_value("Curr offered")) == (16.0, 8.0)
    assert cs.get_value("Max curr %") == 100
    assert (cs.get_value("I1"), cs.get_value("I2"), cs.get_value("U2")) == (None, 5.0, 230)
    assert (cs.get_value("I3"), cs.get_value("E total")) == (None, None)
    await cs.close()


async def test_lock_and_session_energy_follow_the_session(hass):
    from custom_components.keba_kecontact_p40.sensor import SENSOR_TYPES, KebaSensor

    fake = FakeApi()
    active = _state(session_active=True, meter=_meter([], value=2_500_000))
    fake.states = [active, _state(session_active=True, meter=_meter([])), _state(), active]
    fake.sessions = [_session("BLOCKED")]  # open, the car draws no power: still authorized
    cs = _station(hass, fake)
    cs._device_info = api.P40DeviceInfo(device_id="1")
    await cs.coordinator.async_refresh()
    assert (cs.get_value("Authreq"), cs.get_value("E pres")) == (0, 2.5)
    await cs.coordinator.async_refresh()
    assert cs.get_value("E pres") is None  # no meter reading: unknown, not back to 0

    fake.sessions = [_session("CLOSED", end_date=1_798_000_000_000, energy=13_527_600)]
    fake.sessions[0].termination_reason = "UNPLUG_EV"
    await cs.coordinator.async_refresh()
    assert (cs.get_value("Authreq"), cs.get_value("E pres")) == (1, 13.5276)  # not back to 0
    assert (cs.get_value("reason"), cs.get_value("Session ended by")) == (
        "UNPLUG_EV", "Car unplugged"
    )
    ended = KebaSensor(cs, next(d for d in SENSOR_TYPES if d.key == "ended"))
    await ended.async_update()
    assert ended.native_value == datetime.fromtimestamp(1_798_000_000, tz=timezone.utc)
    assert ended.state == ended.native_value.isoformat()  # the timestamp class takes the value

    await cs.coordinator.async_refresh()  # the next session is open but not listed yet
    assert (cs.get_value("Authreq"), cs.get_value("E pres")) == (0, None)  # not the last 13.5


async def test_the_end_of_a_session_that_was_never_listed_is_not_the_end_of_the_one_before(hass):
    fake = FakeApi()
    fake.states = [_state(), _state(session_active=True), _state(), _state(), _state()]
    fake.sessions = [_session("CLOSED", end_date=5000, sid=1)]
    fake.sessions[0].termination_reason = "POWER_LOSS"
    cs = _station(hass, fake)

    async def end():
        await cs.coordinator.async_refresh()
        return cs.get_value("reason"), cs.get_value("Session ended by")

    assert await end() == ("POWER_LOSS", "Power loss")
    fake.sessions = None  # from here the session list cannot be read
    assert await end() == ("POWER_LOSS", "Power loss")  # a session is open: the one before
    assert await end() == (None, None)  # it ended, and how is not known
    cs._force_refresh = True
    fake.sessions = [_session("CLOSED", end_date=5000, sid=1)]  # read again, but not listed yet
    assert await end() == (None, None)
    cs._force_refresh = True
    fake.sessions = [_session("CLOSED", end_date=9000, sid=2), _session("CLOSED", end_date=5000, sid=1)]
    fake.sessions[0].termination_reason = "UNPLUG_EV"
    assert await end() == ("UNPLUG_EV", "Car unplugged")
    await cs.close()


async def test_failed_session_lookup_keeps_the_sessions_and_asks_again_soon(hass):
    fake = FakeApi()
    fake.states = [_state(session_active=True, meter=_meter([], value=3_000_000))] + [
        _state(meter=_meter([], value=3_000_000)) for _ in range(4)
    ]
    fake.sessions = [_session("PWM_CHARGING", sid=2),
                     _session("CLOSED", end_date=5000, sid=1, energy=13_000_000)]
    fake.sessions[1].termination_reason = "POWER_LOSS"
    cs = _station(hass, fake)
    clock = SimpleNamespace(now=1000.0)

    def end():
        return cs.get_value("ended"), cs.get_value("reason"), cs.get_value("Session ended by")

    with patch.object(station, "time", SimpleNamespace(monotonic=lambda: clock.now)):
        await cs.coordinator.async_refresh()
        before = datetime.fromtimestamp(5, tz=timezone.utc)
        assert end() == (before, "POWER_LOSS", "Power loss")  # of the session before
        fake.sessions = None  # the session ends, and the lookup for it fails
        await cs.coordinator.async_refresh()
        assert cs.get_value("E pres") == 3.0  # not the 13 kWh of the session before
        assert end() == (None, None, None)  # nor how that one ended
        await cs.coordinator.async_refresh()
        assert fake.session_calls == 2  # not on every poll
        # the list lags: it still has the ended session as open
        fake.sessions = [_session("PWM_CHARGING", sid=2), _session("CLOSED", end_date=5000, sid=1)]
        clock.now += station.SLOW_RETRY
        await cs.coordinator.async_refresh()
        assert (fake.session_calls, end()) == (3, (None, None, None))
        fake.sessions = [_session("CLOSED", end_date=9000, sid=2, energy=3_000_000)]
        fake.sessions[0].termination_reason = "UNPLUG_EV"
        clock.now += station.SLOW_REFRESH
        await cs.coordinator.async_refresh()
        assert (fake.session_calls, cs.get_value("E pres")) == (4, 3.0)
        assert end() == (datetime.fromtimestamp(9, tz=timezone.utc), "UNPLUG_EV", "Car unplugged")
    await cs.close()
    await cs.close()


@pytest.mark.parametrize(
    "command",
    [
        lambda cs: cs.start("A2D80F8E"),
        lambda cs: cs.stop(),
        lambda cs: cs.unlock_socket(),
        lambda cs: cs.set_current_max_permanent(10),
    ],
)
async def test_refused_command_raises_after_reading_the_wallbox_again(hass, command):
    fake = FakeApi()
    fake.states = [_state(), _state()]
    cs = _station(hass, fake)
    await command(cs)
    assert len(fake.commands) == 1 and len(fake.states) == 1  # sent once, then re-read

    fake.commands_ok = False
    with pytest.raises(HomeAssistantError):
        await command(cs)
    assert len(fake.commands) == 2 and not fake.states
    await cs.close()


async def test_set_current_writes_milliamps_to_load_management(hass):
    fake = FakeApi()
    fake.states = [_state()]
    cs = _station(hass, fake)
    await cs.set_current_max_permanent(10)
    assert fake.commands == [([{"key": "max_available_current", "value": 10000}],)]
    await cs.close()


async def test_restart_refused_raises(hass):
    fake = FakeApi()
    fake.reboot_ok = False
    cs = _station(hass, fake)
    with pytest.raises(HomeAssistantError):
        await cs.restart()
    await cs.close()


# --- config flow and takeover of the old combined `keba` integration's entry ---

FP, OTHER_FP = "ab" * 32, "cd" * 32
NEW_ENTRY = {"host": "wb", "password": "pw", "fingerprint": FP}  # what the flow stores


@pytest.fixture(autouse=True)
def certificate():
    """The certificate the stand-in wallbox shows. A test changes its `return_value`."""
    shown = AsyncMock(return_value=FP)
    with (
        patch(f"{PKG}.certificate_fingerprint", shown),
        patch(f"{PKG}.config_flow.certificate_fingerprint", shown),
    ):
        yield shown


class SetupApi(FakeApi):
    """A wallbox that accepts the login and identifies itself as serial 1."""

    login_ok = True
    auth_error = False

    seen = []  # every host and password a client was given
    certificate = FP  # the one this wallbox shows

    def __init__(self, host=None, session=None, fingerprint=None):
        super().__init__()
        SetupApi.seen.append(host)
        self.fingerprint = fingerprint
        self.states = [_state()] * 5

    p40 = True
    logins = 0

    async def is_p40(self):
        if self.fingerprint != self.certificate:  # as aiohttp does: before anything is sent
            raise api.P40CertificateError("another certificate")
        return self.p40

    serial = "1"
    serial_without_login = True  # False: as firmware 2.4.0, which names it only after the login

    async def reported_serial(self):
        return self.serial if self.serial_without_login else None

    async def login(self, username="admin", password=""):
        SetupApi.logins += 1
        SetupApi.seen.append(password)
        if self.auth_error:
            raise api.P40AuthError("rejected")
        return self.login_ok

    async def get_device_info(self):
        return api.P40DeviceInfo(
            device_id=self.serial, model="KEBA P40", webconfigurl=BASE,
            hw_version="07", mac_addresses=("00:60:b5:00:00:01",),
        )

    async def get_wallbox(self, serial_number=None, prefer=None):
        return {"serialNumber": self.serial}

    async def close(self):
        pass


def _old_entry(hass, unique_id="1", **kwargs):
    mock_integration(
        hass,
        MockModule(
            OLD_DOMAIN,
            # None, not True: the stand-in has a core domain, and core may no longer return a boolean
            async_setup_entry=AsyncMock(return_value=None),
            async_unload_entry=AsyncMock(return_value=None),
        ),
    )
    mock_platform(hass, f"{OLD_DOMAIN}.config_flow")
    old = MockConfigEntry(
        domain=OLD_DOMAIN, unique_id=unique_id, title="KEBA P40",
        data={"host": "wb", "password": "pw", "device_type": "p40"},
        options={"rfid": "abc", "rfid_class": "red"},
        **kwargs,
    )
    old.add_to_hass(hass)
    return old


@pytest.fixture
def old_integration_loadable():
    """Let Home Assistant set up an entry of the stand-in old integration."""

    class OldFlow(ConfigFlow):
        VERSION = 1

    with mock_config_flow(OLD_DOMAIN, OldFlow):
        yield


async def _start_flow(hass):
    return await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})


@pytest.fixture
def no_setup():
    """Create entries without setting them up.

    Name it before `hass` in a test's arguments: Home Assistant unloads the entries when
    `hass` is torn down, and an entry that was never set up has nothing to close.
    """
    with patch.multiple(
        PKG,
        async_setup_entry=AsyncMock(return_value=True),
        async_unload_entry=AsyncMock(return_value=True),
    ):
        yield


# What the combined integration created for a P40, read from a running installation.
OLD_P40_ENTITIES = {
    "binary_sensor": [
        "Plug_locked", "Authreq", "AuthON", "X2 phaseSwitch",
        "State_on", "Plug_EV", "Session Active",
    ],
    "button": ["request_data", "restart"],
    "lock": ["Authreq"],
    "number": ["Curr user"],
    "sensor": [
        "RFID tag", "PF", "U1", "U2", "U3", "I1", "I2", "I3", "Max curr",
        "Max curr %", "Curr HW", "Output", "Input", "State", "Plug", "Session ID", "E start",
        "started", "ended", "reason", "Phases Supported", "Raw State", "Error Code", "Model",
        "Firmware Version", "P", "Curr offered", "Phase Used", "E pres", "Curr user",
        "State_details", "Temperature", "E total",
    ],
}


async def test_user_flow_creates_entry(no_setup, hass, enable_custom_integrations):
    with patch(f"{PKG}.config_flow.P40ApiClient", SetupApi):
        result = await _start_flow(hass)
        assert (result["type"], result["step_id"]) == ("form", "user")
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "wb", "password": "pw"}
        )
    assert result["type"] == "create_entry"
    assert (result["title"], result["result"].unique_id) == ("KEBA P40", "1")


async def test_user_flow_reports_failed_login(hass, enable_custom_integrations):
    with patch(f"{PKG}.config_flow.P40ApiClient", SetupApi):
        result = await _start_flow(hass)
        with patch.object(SetupApi, "login_ok", False):  # the wallbox answers 503, say
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {"host": "wb", "password": "pw"}
            )
        assert (result["type"], result["errors"]) == ("form", {"base": "cannot_connect"})
        with patch.object(SetupApi, "auth_error", True):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {"host": "wb", "password": "wrong"}
            )
    assert (result["type"], result["errors"]) == ("form", {"base": "invalid_auth"})


async def test_user_flow_sends_no_password_to_a_host_that_is_no_p40(
    hass, enable_custom_integrations
):
    with patch(f"{PKG}.config_flow.P40ApiClient", SetupApi), patch.object(
        SetupApi, "p40", False
    ), patch.object(SetupApi, "logins", 0):
        result = await _start_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "nas", "password": "pw"}
        )
        assert SetupApi.logins == 0
    assert (result["type"], result["errors"]) == ("form", {"base": "cannot_connect"})


async def test_adding_a_wallbox_again_gives_it_the_new_address(
    no_setup, hass, enable_custom_integrations
):
    entry = MockConfigEntry(domain=DOMAIN, unique_id="1", data={"host": "old", "password": "pw"})
    entry.add_to_hass(hass)
    with patch(f"{PKG}.config_flow.P40ApiClient", SetupApi):
        result = await _start_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "wb", "password": "pw"}
        )
        await hass.async_block_till_done()
    assert (result["type"], result["reason"]) == ("abort", "reconfigure_successful")
    assert entry.data == {"host": "wb", "password": "pw", "fingerprint": FP}


async def test_adding_a_wallbox_again_brings_it_back_after_a_rejected_password(
    hass, enable_custom_integrations
):
    # stored with quotes around the serial number, as an earlier version could
    entry = MockConfigEntry(domain=DOMAIN, unique_id='"1"', data={"host": "wb", "password": "old"})
    entry.add_to_hass(hass)
    with patch(f"{PKG}.P40ApiClient", SetupApi), patch(f"{PKG}.config_flow.P40ApiClient", SetupApi):
        with patch.object(SetupApi, "auth_error", True):
            assert not await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.SETUP_ERROR
        result = await _start_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "wb", "password": "new"}
        )
        await hass.async_block_till_done()
        assert (result["type"], result["reason"]) == ("abort", "reconfigure_successful")
        assert [e.unique_id for e in hass.config_entries.async_entries(DOMAIN)] == ['"1"']
        assert (entry.data["password"], entry.state) == ("new", ConfigEntryState.LOADED)
        assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)  # question answered
        ent_reg = er.async_get(hass)  # the entities keep the IDs made from the stored form
        assert ent_reg.async_get_entity_id("sensor", DOMAIN, f'{DOMAIN}-"1"-P')
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_secrets_are_masked_and_the_rfid_tag_can_be_removed(
    no_setup, hass, enable_custom_integrations
):
    from custom_components.keba_kecontact_p40 import config_flow

    assert config_flow.STEP_USER_SCHEMA.schema["password"].config["type"] == "password"
    entry = MockConfigEntry(domain=DOMAIN, unique_id="1", data={"host": "wb"}, options={"rfid": "abc"})
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    schema = result["data_schema"].schema
    (field,) = schema
    assert (field.description, schema[field].config["type"]) == (
        {"suggested_value": "abc"}, "password"
    )
    # The frontend leaves an emptied field out of what it sends
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()
    assert (result["type"], entry.options) == ("create_entry", {})


async def test_rejected_password_asks_for_the_new_one_and_sets_up_with_it(
    hass, enable_custom_integrations
):
    entry = MockConfigEntry(domain=DOMAIN, unique_id="1", data={"host": "wb", "password": "old"})
    entry.add_to_hass(hass)
    with patch(f"{PKG}.P40ApiClient", SetupApi), patch(f"{PKG}.config_flow.P40ApiClient", SetupApi):
        with patch.object(SetupApi, "auth_error", True):
            assert not await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
            assert entry.state is ConfigEntryState.SETUP_ERROR  # not retried with that password
            (flow,) = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
            assert (flow["context"]["source"], flow["step_id"]) == ("reauth", "reauth_confirm")
            result = await hass.config_entries.flow.async_configure(
                flow["flow_id"], {"password": "wrong"}
            )
            assert (result["type"], result["errors"]) == ("form", {"base": "invalid_auth"})
        result = await hass.config_entries.flow.async_configure(
            flow["flow_id"], {"password": "new"}
        )
        await hass.async_block_till_done()
        assert (result["type"], result["reason"]) == ("abort", "reauth_successful")
        assert entry.data == {"host": "wb", "password": "new", "fingerprint": FP}
        assert entry.state is ConfigEntryState.LOADED
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_flow_does_not_offer_a_disabled_old_entry(
    no_setup, hass, enable_custom_integrations
):
    _old_entry(hass, disabled_by=ConfigEntryDisabler.USER)
    with patch(f"{PKG}.config_flow.P40ApiClient", SetupApi):
        result = await _start_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "wb", "password": "pw"}
        )
    assert (result["type"], result["data"]) == ("create_entry", NEW_ENTRY)


async def test_migrate_form_does_not_move_an_entry_disabled_meanwhile(
    no_setup, hass, enable_custom_integrations
):
    old = _old_entry(hass)
    with patch(f"{PKG}.config_flow.P40ApiClient", SetupApi):
        result = await _start_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "wb", "password": "pw"}
        )
        assert result["step_id"] == "migrate"
        await hass.config_entries.async_set_disabled_by(old.entry_id, ConfigEntryDisabler.USER)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert (result["type"], result["data"]) == ("create_entry", NEW_ENTRY)


async def test_flow_asks_before_moving_the_old_entry_and_reads_none_of_its_secrets(
    no_setup, hass, enable_custom_integrations
):
    old = _old_entry(hass)  # stores another host, password and RFID tag
    hass.config_entries.async_update_entry(old, data={**old.data, "host": "stale", "password": "x"})
    _old_entry(hass, unique_id="2")  # another wallbox: not the one this flow is about
    er.async_get(hass).async_get_or_create("sensor", OLD_DOMAIN, "keba-1-P", config_entry=old)
    er.async_get(hass).async_get_or_create(  # not moved, so not counted
        "sensor", OLD_DOMAIN, "keba-1-RFID class", config_entry=old
    )
    with patch(f"{PKG}.config_flow.P40ApiClient", SetupApi), patch.object(SetupApi, "seen", []):
        result = await _start_flow(hass)
        assert (result["type"], result["step_id"]) == ("form", "user")  # typed, not taken over
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "wb", "password": "pw"}
        )
        assert (result["type"], result["step_id"]) == ("form", "migrate")
        assert result["description_placeholders"] == {"name": "KEBA P40", "entities": "1"}
        assert not hass.config_entries.async_entries(DOMAIN)  # nothing yet without the yes
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        assert SetupApi.seen == ["wb", "pw"]  # only what was typed went to a wallbox
    entry = result["result"]
    assert entry.data == {**NEW_ENTRY, "take_over": old.entry_id}
    assert (entry.unique_id, entry.options) == ("1", {})


async def test_migrate_form_does_not_move_an_entry_that_took_the_named_ones_place(
    no_setup, hass, enable_custom_integrations
):
    old = _old_entry(hass)
    with patch(f"{PKG}.config_flow.P40ApiClient", SetupApi):
        result = await _start_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "wb", "password": "pw"}
        )
        assert result["step_id"] == "migrate"
        await hass.config_entries.async_remove(old.entry_id)
        _old_entry(hass)  # the same wallbox, set up again: not what the form asked about
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert (result["type"], result["data"]) == ("create_entry", NEW_ENTRY)


# with quotes: as a wallbox that answers /serialnumber with a JSON string was stored
@pytest.mark.parametrize("serial", ["1", '"1"'])
async def test_setup_takes_over_old_entry_and_keeps_entity_ids(
    hass, enable_custom_integrations, old_integration_loadable, serial
):
    old = _old_entry(hass, unique_id=serial, pref_disable_polling=True)
    assert await hass.config_entries.async_setup(old.entry_id)  # still running, as after an update
    dev_reg, ent_reg = dr.async_get(hass), er.async_get(hass)
    device = dev_reg.async_get_or_create(
        config_entry_id=old.entry_id, identifiers={(OLD_DOMAIN, serial)}, name="KEBA KEBA P40"
    )
    dev_reg.async_update_device(device.id, name_by_user="Wallbox")
    power = ent_reg.async_get_or_create(
        "sensor", OLD_DOMAIN, f"keba-{serial}-P", config_entry=old, device_id=device.id
    )
    ent_reg.async_update_entity(power.entity_id, new_entity_id="sensor.my_power")
    # an entity this version no longer has: it never showed a value
    ent_reg.async_get_or_create(
        "sensor", OLD_DOMAIN, f"keba-{serial}-RFID class", config_entry=old, device_id=device.id
    )
    # what an unloaded entity leaves behind
    hass.states.async_set("sensor.my_power", "unavailable", {"restored": True})

    new = MockConfigEntry(
        domain=DOMAIN, unique_id=serial,
        data={"host": "wb", "password": "pw", "take_over": old.entry_id},
    )
    new.add_to_hass(hass)
    with patch(f"{PKG}.P40ApiClient", SetupApi):
        assert await hass.config_entries.async_setup(new.entry_id)
        await hass.async_block_till_done()

    assert hass.config_entries.async_entries(OLD_DOMAIN) == []
    # once: no later setup looks again. Made before version 5.3: its certificate is pinned now
    assert new.data == NEW_ENTRY
    moved = ent_reg.async_get("sensor.my_power")
    assert (moved.platform, moved.config_entry_id) == (DOMAIN, new.entry_id)
    assert moved.unique_id == f"{DOMAIN}-{serial}-P"
    assert hass.states.get("sensor.my_power").state != "unavailable"  # the new entity owns it
    assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"{DOMAIN}-{serial}-P") == "sensor.my_power"
    moved_device = dev_reg.async_get(device.id)
    assert moved_device.config_entry_id == new.entry_id
    assert moved_device.identifiers == {(DOMAIN, serial)}
    assert moved_device.name_by_user == "Wallbox"
    assert len(dev_reg.devices) == 1  # no second device next to the old one
    assert moved_device.sw_version == "1.5.4"  # the software package, not the REST API's version
    assert (moved_device.name, moved_device.manufacturer) == ("KEBA P40", "KEBA")
    # the serial number is shown without the quotes an old entry's ID keeps
    assert (moved_device.serial_number, moved_device.hw_version) == ("1", "07")
    assert moved_device.connections == {(dr.CONNECTION_NETWORK_MAC, "00:60:b5:00:00:01")}
    # a model that is no product key is shown as it is, and not a second time as its ID
    assert (moved_device.model, moved_device.model_id) == ("KEBA P40", None)
    assert moved_device.configuration_url == BASE
    assert new.pref_disable_polling
    # the entities, by unique ID, that the combined integration created for a P40, without
    # the two that never showed a value of their own
    created = {
        (e.domain, e.unique_id) for e in er.async_entries_for_config_entry(ent_reg, new.entry_id)
    }
    added_since = {  # what versions 5.4 and 5.5 have on top
        ("button", "start_charging"), ("button", "stop_charging"),
        ("switch", "In service"), ("number", "Power limit"), ("update", "Firmware"),
        ("sensor", "Error"), ("sensor", "Metering firmware"), ("sensor", "Safety firmware"),
        ("sensor", "REST API version"), ("sensor", "Session ended by"),
    }
    assert created == {
        (d, f"{DOMAIN}-{serial}-{key}")
        for d, key in [(d, key) for d, keys in OLD_P40_ENTITIES.items() for key in keys]
        + sorted(added_since)
    }
    assert all(e.device_id == device.id for e in ent_reg.entities.values())
    assert await hass.config_entries.async_unload(new.entry_id)


async def test_flow_keeps_the_serial_number_as_the_old_entry_wrote_it(
    no_setup, hass, enable_custom_integrations
):
    _old_entry(hass, unique_id='"1"')
    with patch(f"{PKG}.config_flow.P40ApiClient", SetupApi):
        result = await _start_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "wb", "password": "pw"}
        )
        assert result["step_id"] == "migrate"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["result"].unique_id == '"1"'  # the moved entities' IDs are made from it


async def test_an_ignored_offer_is_no_second_entry_of_a_wallbox(hass, enable_custom_integrations):
    MockConfigEntry(domain=DOMAIN, unique_id="1", source="ignore").add_to_hass(hass)
    quoted = MockConfigEntry(domain=DOMAIN, unique_id='"1"', data={"host": "wb"})
    quoted.add_to_hass(hass)
    with patch(f"{PKG}.P40ApiClient", SetupApi):
        assert await hass.config_entries.async_setup(quoted.entry_id)
        await hass.async_block_till_done()
        assert await hass.config_entries.async_unload(quoted.entry_id)


async def test_a_wallbox_stored_twice_is_polled_by_one_entry(hass, enable_custom_integrations):
    plain = MockConfigEntry(domain=DOMAIN, unique_id="1", data={"host": "wb"})
    quoted = MockConfigEntry(domain=DOMAIN, unique_id='"1"', data={"host": "wb"})
    plain.add_to_hass(hass)
    quoted.add_to_hass(hass)
    with patch(f"{PKG}.P40ApiClient", SetupApi):
        await hass.config_entries.async_setup(plain.entry_id)  # sets up both
        await hass.async_block_till_done()
        assert (plain.state, quoted.state) == (
            ConfigEntryState.LOADED, ConfigEntryState.SETUP_ERROR
        )
        assert await hass.config_entries.async_unload(plain.entry_id)


@pytest.mark.parametrize(
    ("login_ok", "entry_serial"),
    [(False, "1"), (True, "2")],  # login refused; the host answers as wallbox 1, not 2
)
async def test_setup_leaves_the_old_entry_alone_until_the_wallbox_is_confirmed(
    hass, enable_custom_integrations, old_integration_loadable, login_ok, entry_serial
):
    old = _old_entry(hass, unique_id=entry_serial)
    assert await hass.config_entries.async_setup(old.entry_id)
    ent_reg = er.async_get(hass)
    power = ent_reg.async_get_or_create("sensor", OLD_DOMAIN, "keba-1-P", config_entry=old)

    new = MockConfigEntry(
        domain=DOMAIN, unique_id=entry_serial,
        data={"host": "wb", "password": "pw", "take_over": old.entry_id},
    )
    new.add_to_hass(hass)
    with patch(f"{PKG}.P40ApiClient", SetupApi), patch.object(SetupApi, "login_ok", login_ok):
        assert not await hass.config_entries.async_setup(new.entry_id)

    assert old.state is ConfigEntryState.LOADED
    assert ent_reg.async_get(power.entity_id).platform == OLD_DOMAIN
    assert new.data["take_over"] == old.entry_id  # still to do once the wallbox answers


@pytest.mark.parametrize("named", [None, "the entry of another wallbox"])
async def test_setup_moves_only_the_old_entry_the_user_confirmed(
    hass, enable_custom_integrations, old_integration_loadable, named
):
    old = _old_entry(hass)  # this wallbox, but no form asked about it
    other = _old_entry(hass, unique_id="2")
    assert await hass.config_entries.async_setup(old.entry_id)  # sets up both `keba` entries
    await hass.async_block_till_done()
    ent_reg = er.async_get(hass)
    power = ent_reg.async_get_or_create("sensor", OLD_DOMAIN, "keba-1-P", config_entry=old)
    data = {"host": "wb", "password": "pw"} | ({"take_over": other.entry_id} if named else {})
    new = MockConfigEntry(domain=DOMAIN, unique_id="1", data=data)
    new.add_to_hass(hass)

    with patch(f"{PKG}.P40ApiClient", SetupApi):
        assert await hass.config_entries.async_setup(new.entry_id)
        await hass.async_block_till_done()

    assert (old.state, other.state) == (ConfigEntryState.LOADED,) * 2
    assert ent_reg.async_get(power.entity_id).platform == OLD_DOMAIN
    assert "take_over" not in new.data
    assert await hass.config_entries.async_unload(new.entry_id)


# --- certificate pinning, discovery, diagnostics ---

async def test_fingerprint_is_the_sha256_of_the_certificate_the_host_shows():
    writer = MagicMock()
    writer.get_extra_info.return_value.getpeercert.return_value = b"certificate"
    with patch("asyncio.open_connection", AsyncMock(return_value=(None, writer))) as connect:
        fingerprint = await api.certificate_fingerprint("wb")
    assert fingerprint == hashlib.sha256(b"certificate").hexdigest()
    assert connect.await_args.args == ("wb", 8443)
    writer.get_extra_info.return_value.getpeercert.assert_called_once_with(binary_form=True)
    writer.close.assert_called_once()


async def test_every_request_of_a_pinned_client_checks_the_certificate(aioclient_mock):
    session = aioclient_mock.create_session(asyncio.get_running_loop())
    assert api.P40ApiClient("wb", session)._ssl is False  # none stored: any certificate
    client = api.P40ApiClient("wb", session, FP)
    assert client._ssl.fingerprint == bytes.fromhex(FP)
    checks, send = [], session._request

    async def spy(method, url, **kwargs):
        # no redirect is followed: it could lead to plain HTTP, where no certificate is shown
        checks.append(kwargs.get("ssl") if kwargs.get("allow_redirects") is False else "redirects")
        return await send(method, url, **kwargs)

    session._request = spy
    aioclient_mock.get(BASE + "/version", text='"2.5.1"')
    aioclient_mock.get(BASE + "/serialnumber", status=500)  # is_p40 goes by the version then
    assert await api.P40ApiClient("wb", session, FP).is_p40()
    assert len(checks) == 2 and checks[0].fingerprint == checks[1].fingerprint == bytes.fromhex(FP)
    del checks[:]
    aioclient_mock.clear_requests()
    aioclient_mock.get(BASE + "/serialnumber", text="1234567")
    aioclient_mock.get(BASE + "/version", text='"2.5.1"')
    aioclient_mock.post(BASE + "/v2/jwt/login", json={"accessToken": "a", "refreshToken": "r"})
    aioclient_mock.post(BASE + "/v2/jwt/refresh", json={"accessToken": "b"})
    aioclient_mock.get(BASE + "/v2/wallboxes", json={"wallboxes": [{"serialNumber": "1234567"}]})
    assert await client.is_p40()
    assert await client.login(password="pw")
    assert await client._refresh_access_token("a")
    aioclient_mock.get(BASE + "/v2/configs/system/device_info", json={"configs": []})
    aioclient_mock.get(BASE + "/v2/configs/network", json={"data": []})
    assert await client.get_device_info()
    # serial number, login, refresh, version, wallbox list, device information, network
    assert len(checks) == 7 and all(check is client._ssl for check in checks)

    # Another certificate: nothing is sent, and it is not an ordinary failed request
    aioclient_mock.clear_requests()
    changed = aiohttp.ServerFingerprintMismatch(b"a" * 32, b"b" * 32, "wb", 8443)
    aioclient_mock.get(BASE + "/serialnumber", exc=changed)
    aioclient_mock.get(BASE + "/v2/wallboxes/1", exc=changed)
    with pytest.raises(api.P40CertificateError):
        await api.P40ApiClient("wb", session, FP).is_p40()
    with pytest.raises(api.P40AuthError):  # what polling and commands already turn into a question
        await client.get_wallbox_state("1")
    await session.close()


async def test_setup_pins_an_entry_of_an_earlier_version_and_reads_no_certificate_after(
    hass, enable_custom_integrations, certificate
):
    entry = MockConfigEntry(domain=DOMAIN, unique_id="1", data={"host": "wb", "password": "pw"})
    entry.add_to_hass(hass)
    with patch(f"{PKG}.P40ApiClient", SetupApi):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.data["fingerprint"] == FP
        assert entry.runtime_data._api.fingerprint == FP
        certificate.reset_mock()
        certificate.return_value = OTHER_FP  # whatever shows up later is not trusted by itself
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.data["fingerprint"] == FP
        certificate.assert_not_awaited()
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_another_certificate_is_asked_about_before_anything_is_sent(
    hass, enable_custom_integrations, certificate
):
    entry = MockConfigEntry(domain=DOMAIN, unique_id="1", data=NEW_ENTRY)
    entry.add_to_hass(hass)
    certificate.return_value = OTHER_FP
    with (
        patch(f"{PKG}.P40ApiClient", SetupApi),
        patch(f"{PKG}.config_flow.P40ApiClient", SetupApi),
        patch.object(SetupApi, "certificate", OTHER_FP),
        patch.object(SetupApi, "logins", 0),
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert (entry.state, SetupApi.logins) == (ConfigEntryState.SETUP_ERROR, 0)
        (flow,) = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        assert (flow["context"]["source"], flow["step_id"]) == ("reauth", "certificate")
        shown = await hass.config_entries.flow.async_configure(flow["flow_id"])
        assert shown["description_placeholders"] == {
            "name": entry.title, "host": "wb", "old": FP, "new": OTHER_FP
        }
        assert entry.data["fingerprint"] == FP  # not before the user says so
        result = await hass.config_entries.flow.async_configure(flow["flow_id"], {})
        await hass.async_block_till_done()
        assert (result["type"], result["reason"]) == ("abort", "certificate_accepted")
        assert (entry.data, entry.state) == (
            {**NEW_ENTRY, "fingerprint": OTHER_FP}, ConfigEntryState.LOADED
        )
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_flow_sends_the_password_only_to_the_certificate_it_stores(
    no_setup, hass, enable_custom_integrations, certificate
):
    with patch(f"{PKG}.config_flow.P40ApiClient", SetupApi), patch.object(SetupApi, "logins", 0):
        result = await _start_flow(hass)
        # the address answers with one certificate when it is read and another one after
        with patch.object(SetupApi, "certificate", OTHER_FP):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {"host": "wb", "password": "pw"}
            )
            assert (result["type"], result["errors"], SetupApi.logins) == (
                "form", {"base": "cannot_connect"}, 0  # not "the password was rejected"
            )
        certificate.side_effect = OSError("refused")
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "wb", "password": "pw"}
        )
        assert (result["errors"], SetupApi.logins) == ({"base": "cannot_connect"}, 0)
        certificate.side_effect = None
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "wb", "password": "pw"}
        )
    assert (result["type"], result["data"]) == ("create_entry", NEW_ENTRY)


def _announcement(**properties):
    return ZeroconfServiceInfo(
        ip_address=ip_address("192.0.2.7"), ip_addresses=[ip_address("192.0.2.7")], port=8443,
        hostname="p40.local.", type="_rest-P40-keba-wallbox._tcp.local.",
        name="p40._rest-P40-keba-wallbox._tcp.local.", properties=properties,
    )


async def _discover(hass, **properties):
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "zeroconf"}, data=_announcement(**properties)
    )


async def test_an_announced_wallbox_is_offered_with_its_address_and_still_asks_for_the_password(
    no_setup, hass, enable_custom_integrations, certificate
):
    with patch(f"{PKG}.config_flow.P40ApiClient", SetupApi), patch.object(SetupApi, "seen", []):
        result = await _discover(hass, serialnumber="1")
        assert (result["type"], result["step_id"]) == ("form", "user")
        host = next(key for key in result["data_schema"].schema if key == "host")
        assert host.description == {"suggested_value": "192.0.2.7"}
        assert SetupApi.seen == []  # nothing goes to an address someone announced,
        certificate.assert_not_awaited()  # and nothing is read from it
        assert (await _discover(hass, serialnumber="1"))["reason"] == "already_in_progress"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "192.0.2.7", "password": "pw"}
        )
    assert (result["type"], result["data"]) == ("create_entry", {**NEW_ENTRY, "host": "192.0.2.7"})
    assert result["result"].unique_id == "1"


async def test_an_announcement_changes_nothing_about_a_wallbox_that_is_set_up(
    no_setup, hass, enable_custom_integrations
):
    entry = MockConfigEntry(domain=DOMAIN, unique_id='"1"', data=NEW_ENTRY)
    entry.add_to_hass(hass)
    with patch(f"{PKG}.config_flow.P40ApiClient", SetupApi):
        result = await _discover(hass, serialnumber="1")
        assert (result["type"], result["reason"]) == ("abort", "already_configured")
        assert entry.data == NEW_ENTRY  # the address stays the one its owner entered
        result = await _discover(hass, alias="no serial number")
        assert (result["type"], result["reason"]) == ("abort", "invalid_discovery")
        # the wallbox at the announced address is another one than announced: one that is set up
        for names_itself, logins in ((True, 0), (False, 1)):  # no password to it, if it says so
            with (
                patch.object(SetupApi, "serial_without_login", names_itself),
                patch.object(SetupApi, "logins", 0),
            ):
                result = await _discover(hass, serialnumber="2")
                result = await hass.config_entries.flow.async_configure(
                    result["flow_id"], {"host": "192.0.2.7", "password": "other"}
                )
                assert (result["type"], result["reason"]) == ("abort", "unique_id_mismatch")
                assert (entry.data, SetupApi.logins) == (NEW_ENTRY, logins)
        # a wallbox its owner chose to ignore is not offered again, and is in nobody's way
        MockConfigEntry(domain=DOMAIN, unique_id="5", source="ignore").add_to_hass(hass)
        assert (await _discover(hass, serialnumber="5"))["reason"] == "already_configured"
        with patch.object(SetupApi, "serial", "6"):
            result = await _discover(hass, serialnumber="6")
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {"host": "192.0.2.7", "password": "pw"}
            )
        assert (result["type"], result["result"].unique_id) == ("create_entry", "6")
        # an address the client cannot use
        v6 = _announcement(serialnumber="3")
        v6.ip_address = ip_address("2001:db8::7")
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "zeroconf"}, data=v6
        )
        assert (result["type"], result["reason"]) == ("abort", "invalid_discovery")


async def test_an_offer_that_waits_does_not_block_adding_the_wallbox_by_hand(
    no_setup, hass, enable_custom_integrations
):
    _old_entry(hass)
    with patch(f"{PKG}.config_flow.P40ApiClient", SetupApi):
        await _discover(hass, serialnumber="1")
        result = await _start_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "wb", "password": "pw"}
        )
        assert (result["type"], result["step_id"]) == ("form", "migrate")
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        await hass.async_block_till_done()
    assert result["type"] == "create_entry"
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)  # the offer is gone


@pytest.mark.parametrize(
    ("host", "serial_without_login", "logins_before_the_question"),
    [
        ("wb", True, 0),  # the address it is set up at
        ("wb", False, 0),
        ("new", True, 0),  # a new address, where it names itself
        ("new", False, 1),  # a new address, where it names itself only after the login
    ],
)
async def test_adding_a_wallbox_again_does_not_replace_its_certificate_without_asking(
    no_setup, hass, enable_custom_integrations, certificate,
    host, serial_without_login, logins_before_the_question,
):
    entry = MockConfigEntry(domain=DOMAIN, unique_id="1", data=NEW_ENTRY)
    entry.add_to_hass(hass)
    certificate.return_value = OTHER_FP
    with (
        patch(f"{PKG}.config_flow.P40ApiClient", SetupApi),
        patch.object(SetupApi, "certificate", OTHER_FP),
        patch.object(SetupApi, "serial_without_login", serial_without_login),
        patch.object(SetupApi, "logins", 0),
    ):
        result = await _start_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": host, "password": "new"}
        )
        assert (result["type"], result["step_id"]) == ("form", "certificate")
        assert result["description_placeholders"] == {
            "name": entry.title, "host": host, "old": FP, "new": OTHER_FP
        }
        assert (SetupApi.logins, entry.data) == (logins_before_the_question, NEW_ENTRY)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        await hass.async_block_till_done()
    assert (result["type"], result["reason"]) == ("abort", "reconfigure_successful")
    assert entry.data == {"host": host, "password": "new", "fingerprint": OTHER_FP}


async def test_a_new_password_is_not_sent_to_another_certificate_without_asking(
    no_setup, hass, enable_custom_integrations, certificate
):
    entry = MockConfigEntry(domain=DOMAIN, unique_id="1", data=NEW_ENTRY)
    entry.add_to_hass(hass)
    certificate.side_effect = OSError("no answer")  # when the question for the password opens
    with (
        patch(f"{PKG}.config_flow.P40ApiClient", SetupApi),
        patch.object(SetupApi, "certificate", OTHER_FP),
        patch.object(SetupApi, "logins", 0),
    ):
        result = await entry.start_reauth_flow(hass)
        assert (result["type"], result["step_id"]) == ("form", "reauth_confirm")
        certificate.side_effect, certificate.return_value = None, OTHER_FP
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"password": "new"}
        )
        assert (result["step_id"], SetupApi.logins) == ("certificate", 0)  # no password loop
        assert entry.data == NEW_ENTRY
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        await hass.async_block_till_done()
    assert (result["type"], result["reason"]) == ("abort", "reauth_successful")
    assert entry.data == {"host": "wb", "password": "new", "fingerprint": OTHER_FP}


async def test_diagnostics_show_the_readings_and_none_of_the_secrets(
    hass, enable_custom_integrations
):
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id="1", data={**NEW_ENTRY, "password": "hunter2"},
        options={"rfid": "0a1b2c3d"}, title="Garage 192.0.2.7",
        discovery_keys={"zeroconf": (DiscoveryKey(domain="zeroconf", key="serial-in-key", version=1),)},
    )
    entry.add_to_hass(hass)
    with patch(f"{PKG}.P40ApiClient", SetupApi):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        entry.runtime_data._state_cache["RFID tag"] = "0a1b2c3d"
        report = await async_get_config_entry_diagnostics(hass, entry)
        assert await hass.config_entries.async_unload(entry.entry_id)
    assert report["values"]["State"] is not None and report["model"] == "KEBA P40"
    assert report["data"]["fingerprint"] == FP  # public: it helps to compare
    assert (report["data"]["host"], report["values"]["RFID tag"]) == ("**REDACTED**",) * 2
    text = json.dumps(report, default=str)
    # nor what the owner or a discovery put into the entry around its settings
    assert [s for s in ("hunter2", "0a1b2c3d", "Garage 192.0.2.7", "serial-in-key") if s in text] == []
    # a wallbox that could not be set up: its settings and state, without an error
    assert await async_get_config_entry_diagnostics(hass, entry) == {
        "state": "not_loaded", "data": report["data"], "options": report["options"]
    }


async def test_a_certificate_is_accepted_for_the_wallbox_the_form_named_only(
    no_setup, hass, enable_custom_integrations, certificate
):
    third = "ef" * 32
    one = MockConfigEntry(domain=DOMAIN, unique_id="1", title="One", data=NEW_ENTRY)
    two = MockConfigEntry(
        domain=DOMAIN, unique_id="2", title="Two",
        data={"host": "b", "password": "pw", "fingerprint": third},
    )
    one.add_to_hass(hass)
    two.add_to_hass(hass)
    certificate.return_value = OTHER_FP
    with (
        patch(f"{PKG}.config_flow.P40ApiClient", SetupApi),
        patch.object(SetupApi, "certificate", OTHER_FP),
        patch.object(SetupApi, "serial", "2"),  # wallbox 2 answers at the address of wallbox 1
        patch.object(SetupApi, "logins", 0),
    ):
        result = await _start_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "wb", "password": "new"}
        )
        asked = []
        while result.get("step_id") == "certificate":
            asked.append((result["description_placeholders"]["name"],
                          result["description_placeholders"]["old"], SetupApi.logins))
            result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        await hass.async_block_till_done()
    # each one's own stored certificate was shown before its turn, and no login before both
    assert sorted(asked) == [("One", FP, 0), ("Two", third, 0)]
    assert (result["type"], result["reason"]) == ("abort", "reconfigure_successful")
    assert one.data == NEW_ENTRY
    assert two.data == {"host": "wb", "password": "new", "fingerprint": OTHER_FP}


async def test_an_entry_stored_while_a_flow_logs_in_keeps_its_certificate(
    no_setup, hass, enable_custom_integrations, certificate
):
    class Racing(SetupApi):
        async def login(self, username="admin", password=""):
            if not hass.config_entries.async_entries(DOMAIN):  # another flow got there first
                MockConfigEntry(domain=DOMAIN, unique_id="1", data=NEW_ENTRY).add_to_hass(hass)
            return await super().login(username, password)

    certificate.return_value = OTHER_FP
    with (
        patch(f"{PKG}.config_flow.P40ApiClient", Racing),
        patch.object(SetupApi, "certificate", OTHER_FP),
    ):
        result = await _start_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "new", "password": "new"}
        )
    assert (result["type"], result["step_id"]) == ("form", "certificate")
    (entry,) = hass.config_entries.async_entries(DOMAIN)
    assert entry.data == NEW_ENTRY


async def test_two_forms_to_move_one_old_entry_make_one_entry(
    no_setup, hass, enable_custom_integrations
):
    _old_entry(hass, unique_id='"1"')
    with patch(f"{PKG}.config_flow.P40ApiClient", SetupApi):
        forms = []
        for _ in range(2):
            result = await _start_flow(hass)
            forms.append(await hass.config_entries.flow.async_configure(
                result["flow_id"], {"host": "wb", "password": "pw"}
            ))
        assert [form["step_id"] for form in forms] == ["migrate", "migrate"]
        first = await hass.config_entries.flow.async_configure(forms[0]["flow_id"], {})
        second = await hass.config_entries.flow.async_configure(forms[1]["flow_id"], {})
    assert first["type"] == "create_entry"
    assert (second["type"], second["reason"]) == ("abort", "already_configured")
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_the_serial_number_is_asked_once_for_every_check_made_with_it(aioclient_mock):
    client = api.P40ApiClient("wb", aioclient_mock.create_session(asyncio.get_running_loop()), FP)
    aioclient_mock.get(BASE + "/serialnumber", text="1234567")
    assert await client.is_p40()
    aioclient_mock.clear_requests()
    aioclient_mock.get(BASE + "/serialnumber", status=500)  # as a wallbox can, a moment later
    assert await client.reported_serial() == "1234567"
    assert _calls(aioclient_mock, "GET", "/serialnumber") == []
    await client._session.close()
