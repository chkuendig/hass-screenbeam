"""Config flow for ScreenBeam MoCA adapters."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_SCAN_INTERVAL, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from homeassistant.util.network import is_ip_address

from .api import (
    ScreenBeamAuthError,
    ScreenBeamClient,
    ScreenBeamError,
    async_is_moca_adapter,
)
from .const import (
    CONF_MODEL,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_USERNAME,
    DOMAIN,
    KNOWN_MODELS,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
)
from .decode import Identity

_LOGGER = logging.getLogger(__name__)

_PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
CREDENTIALS_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME, default=DEFAULT_USERNAME): str,
        vol.Required(CONF_PASSWORD): _PASSWORD,
    }
)
USER_SCHEMA = vol.Schema({vol.Required(CONF_HOST): str}).extend(CREDENTIALS_SCHEMA.schema)


def _name(mac: str) -> str:
    # The last four hex digits, as on the label and in UniFi (VSCO-XXXX).
    return f"ScreenBeam {mac.replace(':', '')[-4:].upper()}"


def _title(identity: Identity) -> str:
    return _name(identity.mac)


class ScreenBeamConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for a ScreenBeam adapter."""

    VERSION = 1

    _host: str

    async def _async_validate(
        self, host: str, username: str, password: str
    ) -> tuple[Identity | None, dict[str, str]]:
        client = ScreenBeamClient(async_get_clientsession(self.hass), host, username, password)
        try:
            return await client.async_get_identity(), {}
        except ScreenBeamAuthError:
            return None, {"base": "invalid_auth"}
        except ScreenBeamError:
            return None, {"base": "cannot_connect"}
        except Exception:
            _LOGGER.exception("Unexpected error reading %s", host)
            return None, {"base": "unknown"}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Set up an adapter by address."""
        errors: dict[str, str] = {}
        if user_input is not None:
            identity, errors = await self._async_validate(
                user_input[CONF_HOST], user_input[CONF_USERNAME], user_input[CONF_PASSWORD]
            )
            if identity:
                await self.async_set_unique_id(format_mac(identity.mac))
                self._abort_if_unique_id_configured(updates={CONF_HOST: user_input[CONF_HOST]})
                return self.async_create_entry(title=_title(identity), data=user_input)
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(USER_SCHEMA, user_input),
            errors=errors,
        )

    async def async_step_dhcp(self, discovery_info: DhcpServiceInfo) -> ConfigFlowResult:
        """Handle an adapter seen on DHCP or in a network scan.

        For a configured adapter this keeps the address current: an entry set
        up with an IP address follows the adapter to its new IP and reloads.
        One set up with a hostname is left alone; DNS follows the adapter.
        """
        unique_id = format_mac(discovery_info.macaddress)
        await self.async_set_unique_id(unique_id)
        entry = self.hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, unique_id)
        if entry is not None and not is_ip_address(entry.data[CONF_HOST]):
            return self.async_abort(reason="already_configured")
        self._abort_if_unique_id_configured(updates={CONF_HOST: discovery_info.ip})
        # Unreachable (None) is offered anyway: adapters send their DHCP
        # request while still booting.
        if (
            await async_is_moca_adapter(async_get_clientsession(self.hass), discovery_info.ip)
            is False
        ):
            return self.async_abort(reason="not_moca_adapter")
        self._host = discovery_info.ip
        self.context["title_placeholders"] = {
            "name": _name(format_mac(discovery_info.macaddress)),
            "host": discovery_info.ip,
        }
        return await self.async_step_discovery_confirm()

    async def async_step_discovery_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the credentials of a discovered adapter."""
        errors: dict[str, str] = {}
        if user_input is not None:
            identity, errors = await self._async_validate(
                self._host, user_input[CONF_USERNAME], user_input[CONF_PASSWORD]
            )
            if identity:
                if format_mac(identity.mac) != self.unique_id:
                    # The address now belongs to another adapter.
                    return self.async_abort(reason="unique_id_mismatch")
                return self.async_create_entry(
                    title=_title(identity), data={CONF_HOST: self._host, **user_input}
                )
        return self.async_show_form(
            step_id="discovery_confirm",
            data_schema=CREDENTIALS_SCHEMA,
            errors=errors,
            description_placeholders={"host": self._host},
        )

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """Handle rejected credentials."""
        entry = self._get_reauth_entry()
        self.context["title_placeholders"] = {
            "name": entry.title,
            "host": entry.data[CONF_HOST],
        }
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for new credentials."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            identity, errors = await self._async_validate(
                entry.data[CONF_HOST], user_input[CONF_USERNAME], user_input[CONF_PASSWORD]
            )
            if identity:
                await self.async_set_unique_id(format_mac(identity.mac))
                self._abort_if_unique_id_mismatch()
                return self.async_update_reload_and_abort(entry, data_updates=user_input)
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=self.add_suggested_values_to_schema(
                CREDENTIALS_SCHEMA, {CONF_USERNAME: entry.data[CONF_USERNAME]}
            ),
            errors=errors,
            description_placeholders={"host": entry.data[CONF_HOST]},
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the address or credentials of an adapter."""
        entry = self._get_reconfigure_entry()
        self.context["title_placeholders"] = {
            "name": entry.title,
            "host": entry.data[CONF_HOST],
        }
        errors: dict[str, str] = {}
        if user_input is not None:
            identity, errors = await self._async_validate(
                user_input[CONF_HOST], user_input[CONF_USERNAME], user_input[CONF_PASSWORD]
            )
            if identity:
                await self.async_set_unique_id(format_mac(identity.mac))
                self._abort_if_unique_id_mismatch()
                return self.async_update_reload_and_abort(entry, data_updates=user_input)
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                USER_SCHEMA,
                user_input
                or {CONF_HOST: entry.data[CONF_HOST], CONF_USERNAME: entry.data[CONF_USERNAME]},
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry) -> ScreenBeamOptionsFlow:
        """Return the options flow."""
        return ScreenBeamOptionsFlow()


class ScreenBeamOptionsFlow(OptionsFlow):
    """Options: the model printed on the label, and how often to poll."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Manage the options."""
        if user_input is not None:
            data: dict[str, Any] = {CONF_SCAN_INTERVAL: int(user_input[CONF_SCAN_INTERVAL])}
            if model := (user_input.get(CONF_MODEL) or "").strip():
                data[CONF_MODEL] = model
            return self.async_create_entry(data=data)
        schema = vol.Schema(
            {
                vol.Optional(CONF_MODEL): SelectSelector(
                    SelectSelectorConfig(
                        options=KNOWN_MODELS,
                        custom_value=True,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Required(CONF_SCAN_INTERVAL, default=DEFAULT_SCAN_INTERVAL): NumberSelector(
                    NumberSelectorConfig(
                        min=MIN_SCAN_INTERVAL,
                        max=MAX_SCAN_INTERVAL,
                        step=5,
                        unit_of_measurement="s",
                        mode=NumberSelectorMode.BOX,
                    )
                )
            }
        )
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(schema, self.config_entry.options),
        )
