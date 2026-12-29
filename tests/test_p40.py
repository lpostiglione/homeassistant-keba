"""Tests for the P40 integration: polling/auth load on the wallbox, config flow, takeover.

Needs: pytest-homeassistant-custom-component, aioresponses.
"""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from aioresponses import aioresponses
from homeassistant.config_entries import ConfigFlow
from homeassistant.helpers import device_registry as dr, entity_registry as er
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockModule,
    mock_config_flow,
    mock_integration,
    mock_platform,
)
from yarl import URL

from custom_components.keba_kecontact_p40 import (
    p40_api as api,
    p40_charging_station as station,
)
from custom_components.keba_kecontact_p40.const import DOMAIN, OLD_DOMAIN

PKG = "custom_components.keba_kecontact_p40"
BASE = "https://wb:8443"


def _session(status, end_date=None, sid=1):
    return api.P40SessionInfo(
        id=sid, wallbox_number=1, wallbox_serial_number="1", wallbox_alias=None, status=status,
        starting_meter_value=0, start_date=0, energy_consumed=0, energy_consumed_in_kwh=None,
        duration=None, token_id=None, ending_meter_value=None, end_date=end_date,
        termination_reason=None, transaction_token=None,
    )


def _client():
    client = api.P40ApiClient("wb")
    client._access_token, client._refresh_token = "old", "refresh"
    client._username, client._password = "admin", "pw"
    return client


def _calls(m, method, path):
    return m.requests.get((method, URL(BASE + path)), [])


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
async def test_concurrent_refreshes_hit_the_wallbox_once():
    client = _client()
    with aioresponses() as m:
        m.post(BASE + "/v2/jwt/refresh", payload={"accessToken": "new"})
        results = await asyncio.gather(
            client._refresh_access_token("old"), client._refresh_access_token("old")
        )
        assert results == [True, True]
        assert len(_calls(m, "POST", "/v2/jwt/refresh")) == 1
        assert not _calls(m, "POST", "/v2/jwt/login")
    assert client._access_token == "new" and client._refresh_token == "refresh"
    await client._session.close()


@pytest.mark.asyncio
async def test_rate_limited_refresh_does_not_log_in_again():
    client = _client()
    with aioresponses() as m:
        m.post(BASE + "/v2/jwt/refresh", status=503, body="<html>nginx</html>")
        assert await client._refresh_access_token("old") is False
        assert not _calls(m, "POST", "/v2/jwt/login")
    await client._session.close()


@pytest.mark.asyncio
async def test_rejected_refresh_token_logs_in_again():
    client = _client()
    with aioresponses() as m:
        m.post(BASE + "/v2/jwt/refresh", status=401, payload={"msg": "Token has expired"})
        m.post(BASE + "/v2/jwt/login", payload={"accessToken": "a2", "refreshToken": "r2"})
        assert await client._refresh_access_token("old") is True
    assert (client._access_token, client._refresh_token) == ("a2", "r2")
    await client._session.close()


@pytest.mark.asyncio
async def test_close_logs_out_with_refresh_token():
    client = _client()
    with aioresponses() as m:
        m.post(BASE + "/v2/jwt/logout", payload={"acceptStatus": "ACCEPTED"})
        await client.close()
        (call,) = _calls(m, "POST", "/v2/jwt/logout")
        assert call.kwargs["json"] == {"refreshToken": "refresh"}
        assert call.kwargs["headers"]["Authorization"] == "Bearer old"
    assert client._access_token is None and client._refresh_token is None


# --- coordinator (needs pytest-homeassistant-custom-component for the `hass` fixture) ---

class FakeApi:
    """Stand-in for P40ApiClient: scripted wallbox answers, counts calls."""

    def __init__(self):
        self.states = []  # popped per poll; None = wallbox failed
        self.session_calls = 0
        self.reboot_ok = True

    async def get_wallbox_state(self, serial):
        return self.states.pop(0)

    async def get_load_management_config(self, key):
        return {"data": 16000}

    async def get_sessions(self, serial, limit=10, **kwargs):
        self.session_calls += 1
        return []

    async def reboot(self):
        return self.reboot_ok


def _state(state="IDLE"):
    return api.P40WallboxState(
        number=1, serial_number="1", state=state, vehicle_plugged=False, authorization_enabled=False,
        session_active=False, meter=None, max_phases=3, max_current=16000, phase_used="",
        ip_address="", model="", firmware_version=None, error_code=None, alias=None,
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


async def test_sessions_only_fetched_when_state_changes(hass):
    fake = FakeApi()
    fake.states = [_state(), _state(), _state("CHARGING")]
    cs = _station(hass, fake)
    for _ in range(3):
        await cs.coordinator.async_refresh()
    assert fake.session_calls == 2  # first poll + state change, not the unchanged poll in between
    await cs.close()


async def test_restart_refused_raises(hass):
    from homeassistant.exceptions import HomeAssistantError

    fake = FakeApi()
    fake.reboot_ok = False
    cs = _station(hass, fake)
    with pytest.raises(HomeAssistantError):
        await cs.restart()
    await cs.close()


# --- config flow and takeover of the old combined `keba` integration's entry ---

class SetupApi(FakeApi):
    """A wallbox that accepts the login and identifies itself as serial 1."""

    login_ok = True

    def __init__(self, host=None):
        super().__init__()
        self.states = [_state()] * 5

    async def login(self, username="admin", password=""):
        return self.login_ok

    async def get_device_info(self):
        return api.P40DeviceInfo(device_id="1", model="KEBA P40", webconfigurl=BASE)

    async def get_wallbox(self, serial_number=None):
        return {"serialNumber": "1"}

    async def close(self):
        pass


def _old_entry(hass):
    mock_integration(
        hass,
        MockModule(
            OLD_DOMAIN,
            async_setup_entry=AsyncMock(return_value=True),
            async_unload_entry=AsyncMock(return_value=True),
        ),
    )
    mock_platform(hass, f"{OLD_DOMAIN}.config_flow")
    old = MockConfigEntry(
        domain=OLD_DOMAIN, unique_id="1", title="KEBA P40",
        data={"host": "wb", "password": "pw", "device_type": "p40"},
        options={"rfid": "abc", "rfid_class": "red"},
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


async def test_user_flow_creates_entry(hass, enable_custom_integrations):
    with patch(f"{PKG}.config_flow.P40ApiClient", SetupApi), patch(
        f"{PKG}.async_setup_entry", return_value=True
    ):
        result = await _start_flow(hass)
        assert (result["type"], result["step_id"]) == ("form", "user")
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "wb", "password": "pw"}
        )
    assert result["type"] == "create_entry"
    assert (result["title"], result["result"].unique_id) == ("KEBA P40", "1")


async def test_user_flow_reports_failed_login(hass, enable_custom_integrations):
    with patch(f"{PKG}.config_flow.P40ApiClient", SetupApi), patch.object(
        SetupApi, "login_ok", False
    ):
        result = await _start_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "wb", "password": "wrong"}
        )
    assert (result["type"], result["errors"]) == ("form", {"base": "cannot_connect"})


async def test_flow_offers_to_move_the_old_entry(hass, enable_custom_integrations):
    _old_entry(hass)
    with patch(f"{PKG}.async_setup_entry", return_value=True):
        result = await _start_flow(hass)
        assert (result["type"], result["step_id"]) == ("form", "migrate")
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    entry = result["result"]
    assert entry.data == {"host": "wb", "password": "pw"}
    assert (entry.unique_id, entry.options) == ("1", {"rfid": "abc"})


async def test_setup_takes_over_old_entry_and_keeps_entity_ids(
    hass, enable_custom_integrations, old_integration_loadable
):
    old = _old_entry(hass)
    assert await hass.config_entries.async_setup(old.entry_id)  # still running, as after an update
    dev_reg, ent_reg = dr.async_get(hass), er.async_get(hass)
    device = dev_reg.async_get_or_create(
        config_entry_id=old.entry_id, identifiers={(OLD_DOMAIN, "1")}, name="KEBA KEBA P40"
    )
    dev_reg.async_update_device(device.id, name_by_user="Wallbox")
    power = ent_reg.async_get_or_create(
        "sensor", OLD_DOMAIN, "keba-1-P", config_entry=old, device_id=device.id
    )
    ent_reg.async_update_entity(power.entity_id, new_entity_id="sensor.my_power")
    # what an unloaded entity leaves behind
    hass.states.async_set("sensor.my_power", "unavailable", {"restored": True})

    new = MockConfigEntry(domain=DOMAIN, unique_id="1", data={"host": "wb", "password": "pw"})
    new.add_to_hass(hass)
    with patch(f"{PKG}.P40ApiClient", SetupApi):
        assert await hass.config_entries.async_setup(new.entry_id)
        await hass.async_block_till_done()

    assert hass.config_entries.async_entries(OLD_DOMAIN) == []
    moved = ent_reg.async_get("sensor.my_power")
    assert (moved.platform, moved.config_entry_id) == (DOMAIN, new.entry_id)
    assert moved.unique_id == f"{DOMAIN}-1-P"
    assert hass.states.get("sensor.my_power").state != "unavailable"  # the new entity owns it
    assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"{DOMAIN}-1-P") == "sensor.my_power"
    moved_device = dev_reg.async_get(device.id)
    assert moved_device.config_entries == {new.entry_id}
    assert moved_device.identifiers == {(DOMAIN, "1")}
    assert moved_device.name_by_user == "Wallbox"
    assert len(dev_reg.devices) == 1  # no second device next to the old one
    # the same entity set the combined integration created for a P40
    assert len(er.async_entries_for_config_entry(ent_reg, new.entry_id)) == 46
    assert await hass.config_entries.async_unload(new.entry_id)
