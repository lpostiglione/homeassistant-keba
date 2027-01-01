"""Config flow for the KEBA KeContact P40 integration."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    SOURCE_REAUTH,
    SOURCE_ZEROCONF,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_HOST, CONF_PASSWORD
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import AbortFlow
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
from homeassistant.util.ssl import get_default_no_verify_context
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    CONF_FINGERPRINT,
    CONF_RFID,
    CONF_TAKE_OVER,
    DOMAIN,
    OLD_DOMAIN,
    REMOVED_ENTITIES,
    bare,
)
from keba_kecontact_p40 import (
    KebaP40AuthError,
    KebaP40CertificateError,
    KebaP40Client,
    KebaP40Error,
    certificate_fingerprint,
)

_LOGGER = logging.getLogger(__name__)

# Masked in the forms: the admin password, and the RFID tag, which authorizes charging
SECRET = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))

STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): str,
        vol.Optional(CONF_PASSWORD, default=""): SECRET,
    }
)


class CertificateChanged(HomeAssistantError):
    """A wallbox that is set up shows another certificate than the one stored for it."""

    def __init__(self, entry: ConfigEntry, host: str, shown: str) -> None:
        """Keep the entry, the address that was asked and the fingerprint it showed."""
        super().__init__(f"{host} shows another certificate than the one stored")
        self.entry, self.host, self.shown = entry, host, shown


async def validate_input(
    hass: HomeAssistant, data: Mapping[str, Any], check: Callable[[str, str | None], None]
) -> dict[str, str]:
    """Log in to the wallbox and return its title, serial number and certificate fingerprint.

    The password only goes over a connection that shows the fingerprint returned here.
    `check(fingerprint, serial number)` may refuse by raising. It is asked before the login,
    with the serial number the host reports without one (None if it reports none), and after
    it, with the one from the wallbox list.

    Raises KebaP40AuthError when the wallbox rejects the password, CannotConnect otherwise.
    """
    host = data[CONF_HOST]
    api_client = device_info = None
    try:
        shown = await certificate_fingerprint(host, ssl_context=get_default_no_verify_context())
        api_client = KebaP40Client(
            host,
            data.get(CONF_PASSWORD, ""),
            session=async_get_clientsession(hass, verify_ssl=False),
            fingerprint=shown,
        )
        if await api_client.is_p40():
            check(shown, await api_client.reported_serial())
            await api_client.login()
            device_info = await api_client.get_device_info()
    except (KebaP40AuthError, CertificateChanged, AbortFlow):
        raise
    except Exception as exc:
        _LOGGER.warning("Could not reach a P40 at %s: %r", host, exc)
        raise CannotConnect from exc
    finally:
        if api_client:
            await api_client.close()
    if not device_info:
        raise CannotConnect
    check(shown, device_info.serial_number)
    return {
        "title": device_info.model,
        "unique_id": device_info.serial_number,
        CONF_FINGERPRINT: shown,
    }


class KebaP40ConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for a KEBA P40 charging station."""

    VERSION = 1

    _data: dict[str, Any]  # the host and password the user entered, once they were checked
    _title = ""
    _old_entry_id = ""  # the old entry the migrate form named
    _host: str | None = None  # the address a wallbox announced itself at
    _changed: CertificateChanged | None = None  # what the certificate form asks about
    _accepted: frozenset = frozenset()  # (entry ID, fingerprint) the user accepted there
    _resume: tuple | None = None  # the step to go on with after it, and its input

    async def _validate(
        self, data: Mapping[str, Any], errors: dict[str, str], only: ConfigEntry | None = None
    ) -> dict[str, str] | None:
        """Check host and password. None when they fail, with the reason in `errors`.

        Raises CertificateChanged, which `_ask` turns into the certificate form, if the
        address or the wallbox belongs to an entry (`only`: to that one) that has another
        certificate stored than the one shown, and the user has not accepted it for that entry.
        """
        host = data[CONF_HOST]

        def check(shown: str, serial: str | None) -> None:
            if self.source == SOURCE_ZEROCONF and serial and serial != self.unique_id:
                # Not the wallbox that was offered: nothing is set up or changed in its name
                raise AbortFlow("unique_id_mismatch")
            # Looked up now: another flow may have stored an entry meanwhile
            for entry in [only] if only else self._async_current_entries(include_ignore=False):
                pin = entry.data.get(CONF_FINGERPRINT)
                same = entry.data.get(CONF_HOST) == host or (
                    serial and bare(entry.unique_id) == serial
                )
                if same and pin and pin != shown and (entry.entry_id, shown) not in self._accepted:
                    raise CertificateChanged(entry, host, shown)

        try:
            return await validate_input(self.hass, data, check)
        except KebaP40CertificateError:  # another one than a moment ago, when it was read
            errors["base"] = "cannot_connect"
        except KebaP40AuthError:
            errors["base"] = "invalid_auth"
        except CannotConnect:
            errors["base"] = "cannot_connect"
        return None

    def _entry_of(self, serial: str) -> ConfigEntry | None:
        """Return the entry already set up for this wallbox."""
        return next(
            (
                e
                for e in self._async_current_entries(include_ignore=False)
                if bare(e.unique_id) == serial
            ),
            None,
        )

    def _old_entry(self) -> ConfigEntry | None:
        """Return the entry that version 4 or older of this integration made for this wallbox."""
        return next(
            (
                entry
                for entry in self.hass.config_entries.async_entries(OLD_DOMAIN)
                if entry.data.get("device_type") == "p40"
                and bare(entry.unique_id) == bare(self.unique_id)
                and not entry.disabled_by  # a disabled entry stays as its owner left it
            ),
            None,
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}
        info = None
        if user_input is not None:
            try:
                info = await self._validate(user_input, errors)
            except CertificateChanged as changed:
                return await self._ask(changed, self.async_step_user, user_input)
        if info:
            user_input = {**user_input, CONF_FINGERPRINT: info[CONF_FINGERPRINT]}
            if existing := self._entry_of(info["unique_id"]):
                # Adding a wallbox again is how it gets a new address. It is set up again
                # whatever its state, which also answers an open question for the password.
                for flow in existing.async_get_active_flows(self.hass, {SOURCE_REAUTH}):
                    self.hass.config_entries.flow.async_abort(flow["flow_id"])
                return self.async_update_reload_and_abort(
                    existing, data_updates=user_input, reason="reconfigure_successful"
                )
            # Not stopped by an offer for the same wallbox that waits: this entry ends it
            await self.async_set_unique_id(info["unique_id"], raise_on_progress=False)
            self._data, self._title = user_input, info["title"]
            return await self.async_step_migrate()

        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                STEP_USER_SCHEMA, {CONF_HOST: self._host} if self._host else None
            ),
            errors=errors,
        )

    async def async_step_zeroconf(
        self, discovery_info: ZeroconfServiceInfo
    ) -> ConfigFlowResult:
        """Offer a wallbox that announced itself on the network.

        Only its address comes from the announcement, which anyone on the network can send:
        the user still enters the password, and an entry that exists is left as it is.
        """
        serial = bare(str(discovery_info.properties.get("serialnumber", "")))
        # shortcut: IPv4 only, the API was never tried over IPv6; upgrade when a wallbox
        # announces nothing else
        if not serial.isdigit() or discovery_info.ip_address.version != 4:
            return self.async_abort(reason="invalid_discovery")
        if self._entry_of(serial):
            return self.async_abort(reason="already_configured")
        await self.async_set_unique_id(serial)  # one offer for each wallbox,
        self._abort_if_unique_id_configured()  # and none for one its owner chose to ignore
        self._host = discovery_info.host
        self.context["title_placeholders"] = {"name": f"P40 {serial} ({self._host})"}
        return await self.async_step_user()

    async def async_step_migrate(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask before this wallbox is moved over from the old `keba` domain.

        Nothing the old entry stored (address, password, RFID tag) is read. Setting up the
        new entry moves the old one's device and entities, and removes it.
        """
        if self._entry_of(bare(self.unique_id)):  # set up meanwhile, by another flow
            return self.async_abort(reason="already_configured")
        if user_input is None:
            old = self._old_entry()
            self._old_entry_id = old.entry_id if old else ""
        else:
            # The entry the form named, never one that took its place meanwhile
            old = self.hass.config_entries.async_get_entry(self._old_entry_id)
        if old is None or old.disabled_by:
            return self.async_create_entry(title=self._title, data=self._data)
        if user_input is None:
            dropped = tuple(f"-{key}" for _, key in REMOVED_ENTITIES)
            kept = [
                entity
                for entity in er.async_entries_for_config_entry(
                    er.async_get(self.hass), old.entry_id
                )
                if not entity.unique_id.endswith(dropped)
            ]
            return self.async_show_form(
                step_id="migrate",
                description_placeholders={"name": old.title, "entities": str(len(kept))},
            )
        # Its serial number as the old entry wrote it: the entities' IDs are made from it
        await self.async_set_unique_id(old.unique_id, raise_on_progress=False)
        return self.async_create_entry(
            title=old.title, data={**self._data, CONF_TAKE_OVER: old.entry_id}
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Handle a password the wallbox rejected, or a certificate that is not the stored one."""
        entry = self._get_reauth_entry()
        host = entry.data[CONF_HOST]
        try:
            shown = await certificate_fingerprint(
                host, ssl_context=get_default_no_verify_context()
            )
        except KebaP40Error:
            return await self.async_step_reauth_confirm()  # which checks it when it connects
        if entry.data.get(CONF_FINGERPRINT) not in (None, shown):
            return await self._ask(CertificateChanged(entry, host, shown))
        return await self.async_step_reauth_confirm()

    async def _ask(
        self, changed: CertificateChanged, step=None, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the certificate form, and go on with `step` once the user accepts."""
        self._changed, self._resume = changed, step and (step, user_input)
        return await self.async_step_certificate()

    async def async_step_certificate(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask before another certificate than the stored one is trusted.

        Submitting accepts the one this form names, so a third one would be asked about again.
        """
        changed = self._changed
        if user_input is not None:
            self._accepted |= {(changed.entry.entry_id, changed.shown)}
            if self._resume:  # the form the user had filled in: check it again, and store
                step, pending = self._resume
                return await step(pending)
            return self.async_update_reload_and_abort(
                changed.entry,
                data_updates={CONF_FINGERPRINT: changed.shown},
                reason="certificate_accepted",
            )
        return self.async_show_form(
            step_id="certificate",
            description_placeholders={
                "name": changed.entry.title,
                "host": changed.host,
                "old": changed.entry.data[CONF_FINGERPRINT],
                "new": changed.shown,
            },
        )

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the wallbox's current password."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        info = None
        if user_input is not None:
            try:
                info = await self._validate({**entry.data, **user_input}, errors, entry)
            except CertificateChanged as changed:
                return await self._ask(changed, self.async_step_reauth_confirm, user_input)
        if info:
            if info["unique_id"] != bare(entry.unique_id):
                return self.async_abort(reason="unique_id_mismatch")
            return self.async_update_reload_and_abort(
                entry, data_updates={**user_input, CONF_FINGERPRINT: info[CONF_FINGERPRINT]}
            )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): SECRET}),
            description_placeholders={"name": entry.title, "host": entry.data[CONF_HOST]},
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> KebaP40OptionsFlow:
        """Return the options flow."""
        return KebaP40OptionsFlow()


class KebaP40OptionsFlow(OptionsFlowWithReload):
    """Handle the options of a KEBA P40 charging station."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    # A suggested value, not a default: emptying the field removes the tag
                    vol.Optional(
                        CONF_RFID,
                        description={
                            "suggested_value": self.config_entry.options.get(CONF_RFID)
                        },
                    ): SECRET,
                }
            ),
        )


class CannotConnect(HomeAssistantError):
    """Error to indicate we cannot connect."""
