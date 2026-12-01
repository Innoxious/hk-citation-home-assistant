"""Config flow tests through Home Assistant's real flow manager."""

from ipaddress import ip_address
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    SOURCE_ZEROCONF,
)
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.harman_kardon_citation.api import (
    CitationConnectionError,
    CitationDevice,
    CitationInvalidResponseError,
)
from custom_components.harman_kardon_citation.const import DOMAIN

DEVICE = CitationDevice(
    "Test Oasis",
    "Citation Oasis",
    "test-serial",
    "00:11:22:33:44:55",
    "1.0",
    "Pacific/Auckland",
)


@pytest.fixture
def validate_device():
    """Replace only the network client, leaving real HA flow behavior."""
    with patch(
        "custom_components.harman_kardon_citation.config_flow._async_validate_device",
        AsyncMock(return_value=DEVICE),
    ) as mocked:
        yield mocked


def discovery(model="Citation Oasis", host="192.0.2.20"):
    address = ip_address(host)
    return ZeroconfServiceInfo(
        ip_address=address,
        ip_addresses=[address],
        port=8009,
        hostname="oasis.local.",
        type="_googlecast._tcp.local.",
        name="Test Oasis._googlecast._tcp.local.",
        properties={"md": model},
    )


async def test_user_flow_optional_port_and_hostname(hass, validate_device):
    with patch(
        "custom_components.harman_kardon_citation.async_setup_entry", return_value=True
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        assert result["type"] is FlowResultType.FORM
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "http://OASIS.local/"}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {"host": "oasis.local", "port": 80}
    assert result["result"].unique_id == "00:11:22:33:44:55"
    assert validate_device.await_args.args[1:] == ("oasis.local", 80)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (CitationConnectionError("offline"), "cannot_connect"),
        (CitationInvalidResponseError("wrong device"), "not_citation"),
    ],
)
async def test_user_flow_device_errors(hass, validate_device, error, expected):
    validate_device.side_effect = error
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}, data={"host": "192.0.2.20"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": expected}


async def test_invalid_host_never_connects(hass, validate_device):
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_USER},
        data={"host": "http://user:secret@oasis.local"},
    )
    assert result["errors"] == {"base": "cannot_connect"}
    validate_device.assert_not_awaited()


async def test_duplicate_updates_host_without_new_entry(hass, validate_device):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="00:11:22:33:44:55",
        data={"host": "192.0.2.10", "port": 80},
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_USER},
        data={"host": "192.0.2.20", "port": 8080},
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data == {"host": "192.0.2.20", "port": 8080}


async def test_zeroconf_confirm_ipv6_and_byte_model(hass, validate_device):
    with patch(
        "custom_components.harman_kardon_citation.async_setup_entry", return_value=True
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_ZEROCONF},
            data=discovery(b"Citation Oasis", "2001:db8::1"),
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "confirm"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {"host": "2001:db8::1", "port": 80}


async def test_zeroconf_ignores_other_cast_models(hass, validate_device):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_ZEROCONF}, data=discovery("Google Nest")
    )
    assert result["reason"] == "not_citation"
    validate_device.assert_not_awaited()


async def test_zeroconf_offline_aborts_cleanly(hass, validate_device):
    validate_device.side_effect = CitationConnectionError("offline")
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_ZEROCONF}, data=discovery()
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "cannot_connect"


async def test_reconfigure_preserves_identity_and_reloads(hass, validate_device):
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id="00:11:22:33:44:55", data={"host": "192.0.2.10"}
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    assert result["step_id"] == "reconfigure"
    with patch.object(
        hass.config_entries, "async_reload", AsyncMock(return_value=True)
    ) as reload:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "new-oasis.local", "port": 8080}
        )
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.data == {"host": "new-oasis.local", "port": 8080}
    reload.assert_awaited_once_with(entry.entry_id)


async def test_reconfigure_rejects_different_device(hass, validate_device):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="aa:bb:cc:dd:ee:ff",
        data={"host": "192.0.2.10", "port": 80},
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "192.0.2.20", "port": 80}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "unique_id_mismatch"
    assert entry.data["host"] == "192.0.2.10"
