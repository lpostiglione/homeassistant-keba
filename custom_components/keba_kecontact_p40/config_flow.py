"""Config flow for the KEBA KeContact P40 integration."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_HOST, CONF_PASSWORD
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
import homeassistant.helpers.config_validation as cv

from .const import CONF_RFID, DOMAIN, OLD_DOMAIN
from .p40_api import P40ApiClient

STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): str,
        vol.Optional(CONF_PASSWORD, default=""): str,
    }
)


async def validate_input(data: dict[str, Any]) -> dict[str, str]:
    """Log in to the wallbox and return its title and serial number."""
    api_client = P40ApiClient(data[CONF_HOST])
    try:
        logged_in = await api_client.is_p40() and await api_client.login(
            password=data.get(CONF_PASSWORD, "")
        )
        device_info = await api_client.get_device_info() if logged_in else None
    except Exception as exc:
        raise CannotConnect from exc
    finally:
        await api_client.close()
    if not device_info:
        raise CannotConnect
    return {"title": device_info.model, "unique_id": device_info.device_id}


class KebaP40ConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for a KEBA P40 charging station."""

    VERSION = 1

    _old_entry_id = ""  # the old entry the migrate form named

    def _old_entry(self) -> ConfigEntry | None:
        """Return a P40 entry of the old combined `keba` integration not yet moved here."""
        configured = {entry.unique_id for entry in self._async_current_entries()}
        return next(
            (
                entry
                for entry in self.hass.config_entries.async_entries(OLD_DOMAIN)
                if entry.data.get("device_type") == "p40"
                and entry.unique_id not in configured
                and not entry.disabled_by  # a disabled entry stays as its owner left it
            ),
            None,
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        if user_input is None and (old := self._old_entry()):
            self._old_entry_id = old.entry_id
            return await self.async_step_migrate()

        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                info = await validate_input(user_input)
            except CannotConnect:
                errors["base"] = "cannot_connect"
            else:
                await self.async_set_unique_id(info["unique_id"])
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title=info["title"], data=user_input)

        return self.async_show_form(
            step_id="user", data_schema=STEP_USER_SCHEMA, errors=errors
        )

    async def async_step_migrate(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Offer to move a wallbox over from the old combined `keba` integration.

        Reuses its host and password; setting up the new entry then takes over its
        device and entities.
        """
        # The entry the form named, never another one that became eligible meanwhile.
        old = self.hass.config_entries.async_get_entry(self._old_entry_id)
        if old is None or old.disabled_by:
            return await self.async_step_user()
        if user_input is None:
            return self.async_show_form(
                step_id="migrate",
                description_placeholders={
                    "name": old.title,
                    "host": old.data[CONF_HOST],
                },
            )

        await self.async_set_unique_id(old.unique_id)
        self._abort_if_unique_id_configured()
        data = {
            CONF_HOST: old.data[CONF_HOST],
            CONF_PASSWORD: old.data.get(CONF_PASSWORD, ""),
        }
        try:
            if (await validate_input(data))["unique_id"] != old.unique_id:
                raise CannotConnect
        except CannotConnect:
            # The stored host or password no longer reach this wallbox: ask for them.
            # Setting up the entry made from the answer takes the old one over all the same.
            return self.async_show_form(
                step_id="user",
                data_schema=STEP_USER_SCHEMA,
                errors={"base": "cannot_connect"},
            )
        return self.async_create_entry(
            title=old.title,
            data=data,
            options={k: v for k, v in old.options.items() if k == CONF_RFID},
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> KebaP40OptionsFlow:
        """Return the options flow."""
        return KebaP40OptionsFlow()


class KebaP40OptionsFlow(OptionsFlow):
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
                    vol.Optional(
                        CONF_RFID,
                        default=self.config_entry.options.get(CONF_RFID, ""),
                    ): cv.string,
                }
            ),
        )


class CannotConnect(HomeAssistantError):
    """Error to indicate we cannot connect."""
