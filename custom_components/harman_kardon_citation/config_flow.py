"""Config flow for Harman Kardon Citation devices."""

from __future__ import annotations

import ipaddress
import logging
import re
from typing import Any
from urllib.parse import urlsplit

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from .api import (
    CitationApiClient,
    CitationConnectionError,
    CitationDevice,
    CitationInvalidResponseError,
)
from .const import DEFAULT_PORT, DOMAIN

_LOGGER = logging.getLogger(__name__)


def _normalize_host(host: str) -> str:
    """Validate an IP address or hostname, optionally pasted as an HTTP URL."""
    value = host.strip()
    if not value or any(char.isspace() for char in value):
        raise ValueError("Empty or whitespace-containing host")
    # Bare IPv6 is valid input; urlsplit treats it as a malformed host:port.
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        pass
    parsed = urlsplit(value if "://" in value else f"//{value}")
    if (
        parsed.scheme not in ("", "http", "https")
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or parsed.hostname is None
    ):
        raise ValueError("Expected a host or root HTTP URL")
    # Validate any supplied URL port even though the UI's port field is used.
    parsed.port
    normalized = parsed.hostname.rstrip(".")
    try:
        return str(ipaddress.ip_address(normalized))
    except ValueError:
        pass
    normalized = normalized.encode("idna").decode("ascii").lower()
    if len(normalized) > 253 or any(
        not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
        for label in normalized.split(".")
    ):
        raise ValueError("Invalid hostname")
    return normalized


async def _async_validate_device(
    flow: ConfigFlow, host: str, port: int
) -> CitationDevice:
    """Connect to and identify a Citation device."""
    client = CitationApiClient(host, async_get_clientsession(flow.hass), port)
    return await client.async_get_device()


class CitationConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a Citation config flow."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the flow."""
        self._discovered_host: str | None = None
        self._discovered_port = DEFAULT_PORT
        self._discovered_device: CitationDevice | None = None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle manual configuration."""
        errors: dict[str, str] = {}
        host = ""
        port = DEFAULT_PORT

        if user_input is not None:
            port = user_input.get(CONF_PORT, port)
            try:
                host = _normalize_host(user_input[CONF_HOST])
                device = await _async_validate_device(self, host, port)
            except CitationConnectionError, ValueError:
                errors["base"] = "cannot_connect"
            except CitationInvalidResponseError:
                errors["base"] = "not_citation"
            except Exception:
                _LOGGER.exception("Unexpected error validating Citation device")
                errors["base"] = "unknown"
            else:
                await self.async_set_unique_id(format_mac(device.mac_address))
                self._abort_if_unique_id_configured(
                    updates={CONF_HOST: host, CONF_PORT: port}
                )
                return self.async_create_entry(
                    title=device.name,
                    data={CONF_HOST: host, CONF_PORT: port},
                )

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST, default=host): str,
                    vol.Optional(CONF_PORT, default=port): vol.All(
                        vol.Coerce(int), vol.Range(min=1, max=65535)
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_zeroconf(
        self, discovery_info: ZeroconfServiceInfo
    ) -> ConfigFlowResult:
        """Handle Google Cast zeroconf discovery."""
        model = discovery_info.properties.get("md", "")
        if isinstance(model, bytes):
            model = model.decode(errors="ignore")
        if "citation" not in str(model).casefold():
            return self.async_abort(reason="not_citation")

        host = str(discovery_info.ip_address)
        try:
            device = await _async_validate_device(self, host, DEFAULT_PORT)
        except CitationConnectionError, CitationInvalidResponseError:
            return self.async_abort(reason="cannot_connect")

        await self.async_set_unique_id(format_mac(device.mac_address))
        self._abort_if_unique_id_configured(updates={CONF_HOST: host})

        self._discovered_host = host
        self._discovered_device = device
        self.context["title_placeholders"] = {"name": device.name}
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm a discovered device."""
        assert self._discovered_host is not None
        assert self._discovered_device is not None

        if user_input is not None:
            return self.async_create_entry(
                title=self._discovered_device.name,
                data={
                    CONF_HOST: self._discovered_host,
                    CONF_PORT: self._discovered_port,
                },
            )

        self._set_confirm_only()
        return self.async_show_form(
            step_id="confirm",
            description_placeholders={
                "name": self._discovered_device.name,
                "host": self._discovered_host,
            },
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Allow the host or port to be changed."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        host = entry.data[CONF_HOST]
        port = entry.data.get(CONF_PORT, DEFAULT_PORT)

        if user_input is not None:
            port = user_input.get(CONF_PORT, port)
            try:
                host = _normalize_host(user_input[CONF_HOST])
                device = await _async_validate_device(self, host, port)
            except CitationConnectionError, ValueError:
                errors["base"] = "cannot_connect"
            except CitationInvalidResponseError:
                errors["base"] = "not_citation"
            except Exception:
                _LOGGER.exception("Unexpected error reconfiguring Citation device")
                errors["base"] = "unknown"
            else:
                await self.async_set_unique_id(format_mac(device.mac_address))
                self._abort_if_unique_id_mismatch()
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={CONF_HOST: host, CONF_PORT: port},
                    title=device.name,
                )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST, default=host): str,
                    vol.Required(CONF_PORT, default=port): vol.All(
                        vol.Coerce(int), vol.Range(min=1, max=65535)
                    ),
                }
            ),
            errors=errors,
        )
