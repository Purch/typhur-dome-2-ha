"""Config flow for the Typhur integration."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    CountrySelector,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import TyphurApiClient, TyphurApiError, TyphurAuthError
from .const import (
    CONF_COUNTRY,
    CONF_REGION,
    DEFAULT_COUNTRY_BY_REGION,
    DEFAULT_REGION,
    DOMAIN,
    TYPHUR_API_BY_REGION,
)

_LOGGER = logging.getLogger(__name__)

PASSWORD_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


async def _async_validate(hass: HomeAssistant, data: Mapping[str, Any]) -> str | None:
    """Try the credentials; return an error key, or None when they work."""
    client = TyphurApiClient(
        async_get_clientsession(hass),
        data[CONF_EMAIL],
        data[CONF_PASSWORD],
        data[CONF_REGION],
        data[CONF_COUNTRY],
    )
    try:
        await client.async_login()
        return None if await client.async_get_devices() else "no_devices"
    except TyphurAuthError:
        return "invalid_auth"
    except TyphurApiError:
        return "cannot_connect"
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Unexpected error during Typhur setup")
        return "unknown"


class TyphurConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the initial setup UI for Typhur."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the account and check that it has an air fryer."""
        errors: dict[str, str] = {}

        if user_input is not None:
            data = {**user_input, CONF_EMAIL: user_input[CONF_EMAIL].strip().lower()}

            # Prevent duplicate entries for the same account
            await self.async_set_unique_id(
                f"typhur_{data[CONF_EMAIL]}_{data[CONF_REGION]}"
            )
            self._abort_if_unique_id_configured()

            if error := await _async_validate(self.hass, data):
                errors["base"] = error
            else:
                return self.async_create_entry(
                    title=f"Typhur ({data[CONF_EMAIL]})", data=data
                )

        country = self.hass.config.country
        in_europe = self.hass.config.time_zone.startswith("Europe/")
        schema = vol.Schema(
            {
                vol.Required(CONF_EMAIL): str,
                vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR,
                vol.Required(
                    CONF_REGION, default="eu" if in_europe else DEFAULT_REGION
                ): vol.In(list(TYPHUR_API_BY_REGION)),
                vol.Required(CONF_COUNTRY, default=country or "US"): CountrySelector(),
            }
        )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                schema,
                {k: v for k, v in (user_input or {}).items() if k != CONF_PASSWORD},
            ),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Handle rejected credentials."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the new password."""
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()

        if user_input is not None:
            data = {
                CONF_COUNTRY: DEFAULT_COUNTRY_BY_REGION[entry.data[CONF_REGION]],
                **entry.data,
                **user_input,
            }
            error = await _async_validate(self.hass, data)
            # With no devices the login still worked; Reconfigure fixes the country.
            if error and error != "no_devices":
                errors["base"] = error
            else:
                return self.async_update_reload_and_abort(entry, data=data)

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR}),
            description_placeholders={"email": entry.data[CONF_EMAIL]},
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Correct the account country, without which no devices are found."""
        errors: dict[str, str] = {}
        entry = self._get_reconfigure_entry()

        if user_input is not None:
            data = {**entry.data, **user_input}
            if error := await _async_validate(self.hass, data):
                errors["base"] = error
            else:
                return self.async_update_reload_and_abort(entry, data=data)

        country = (user_input or entry.data).get(
            CONF_COUNTRY, DEFAULT_COUNTRY_BY_REGION[entry.data[CONF_REGION]]
        )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {vol.Required(CONF_COUNTRY, default=country): CountrySelector()}
            ),
            errors=errors,
        )
