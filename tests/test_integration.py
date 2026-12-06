"""Test recovery and reauthentication through Home Assistant config entries."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.config_entries import (
    SOURCE_DHCP,
    SOURCE_REAUTH,
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntryState,
)
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from pytest_homeassistant.common import MockConfigEntry

from custom_components.screenbeam import coordinator as coordinator_module
from custom_components.screenbeam.api import (
    ScreenBeamAuthError,
    ScreenBeamClient,
    ScreenBeamConnectionError,
)
from custom_components.screenbeam.decode import read_identity, read_status

from test_decode import _fixture_call

HOST = "192.0.2.1"
MAC = "d4:47:5a:01:b4:ae"
TITLE = "ScreenBeam B4AE"

pytestmark = pytest.mark.asyncio


@pytest.fixture
def hass_config_dir(tmp_path):
    """Expose the repository's integration in a temporary configuration."""
    components = Path(__file__).resolve().parents[1] / "custom_components"
    (tmp_path / "custom_components").symlink_to(components, target_is_directory=True)
    return str(tmp_path)


@pytest.fixture
def entry(hass):
    """Add a configured adapter."""
    entry = MockConfigEntry(
        domain="screenbeam",
        title=TITLE,
        unique_id=MAC,
        data={"host": HOST, "username": "admin", "password": "password"},
    )
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
def clock(monkeypatch):
    """Advance just the integration's monotonic clock."""
    clock = SimpleNamespace(now=0)
    monkeypatch.setattr(coordinator_module, "time", SimpleNamespace(monotonic=lambda: clock.now))
    return clock


@pytest.fixture
async def adapter(monkeypatch):
    """Mock the adapter reads and leave config entry setup and polling intact."""
    call = _fixture_call("ecb7250_117.json")
    identity = await read_identity(call)
    status = await read_status(call, chip=identity.chip, no_eth_firmware={identity.firmware})
    monkeypatch.setattr(ScreenBeamClient, "async_get_identity", AsyncMock(return_value=identity))
    monkeypatch.setattr(ScreenBeamClient, "async_get_status", AsyncMock(return_value=status))
    return ScreenBeamClient


def _reauth_flows(hass):
    """Return pending reauth flows."""
    return hass.config_entries.flow.async_progress_by_handler(
        "screenbeam", match_context={"source": SOURCE_REAUTH}
    )


@pytest.mark.parametrize("method", ["async_get_identity", "async_get_status"])
async def test_boot_401_then_success(hass, entry, adapter, method):
    read = getattr(adapter, method)
    read.side_effect = [ScreenBeamAuthError("booting"), read.return_value]
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert not _reauth_flows(hass)

    entry.async_cancel_retry_setup()
    await entry.async_setup_locked(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert not _reauth_flows(hass)


@pytest.mark.parametrize("method", ["async_get_identity", "async_get_status"])
async def test_persistent_401_during_setup(hass, entry, adapter, clock, method):
    getattr(adapter, method).side_effect = ScreenBeamAuthError("wrong password")
    assert not await hass.config_entries.async_setup(entry.entry_id)
    for now in (60, 179):
        clock.now = now
        entry.async_cancel_retry_setup()
        await entry.async_setup_locked(hass)
        assert entry.state is ConfigEntryState.SETUP_RETRY
        assert not _reauth_flows(hass)

    clock.now = 180
    entry.async_cancel_retry_setup()
    await entry.async_setup_locked(hass)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert len(_reauth_flows(hass)) == 1


async def test_poll_recovery_and_password_change(hass, entry, adapter, clock):
    assert await hass.config_entries.async_setup(entry.entry_id)
    coordinator = entry.runtime_data
    read = adapter.async_get_status
    read.side_effect = ScreenBeamAuthError("wrong password")
    await coordinator.async_refresh()

    clock.now = 180
    await coordinator.async_refresh()
    assert not _reauth_flows(hass)

    read.side_effect = ScreenBeamConnectionError("offline")
    await coordinator.async_refresh()
    read.side_effect = ScreenBeamAuthError("booting")
    clock.now = 360
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert not coordinator.last_update_success
    assert not _reauth_flows(hass)

    read.side_effect = None
    await coordinator.async_refresh()
    assert coordinator.last_update_success

    read.side_effect = ScreenBeamAuthError("wrong password")
    for now in (420, 480, 599):
        clock.now = now
        await coordinator.async_refresh()
        assert not _reauth_flows(hass)

    clock.now = 600
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(_reauth_flows(hass)) == 1


@pytest.mark.parametrize("source", [SOURCE_USER, SOURCE_DHCP, SOURCE_REAUTH, SOURCE_RECONFIGURE])
async def test_flow_title_placeholders(hass, monkeypatch, source):
    context = {"source": source}
    data = None
    if source in {SOURCE_REAUTH, SOURCE_RECONFIGURE}:
        configured = MockConfigEntry(
            domain="screenbeam", title=TITLE, data={"host": HOST, "username": "admin"},
        )
        configured.add_to_hass(hass)
        context["entry_id"] = configured.entry_id
        if source == SOURCE_REAUTH:
            context["title_placeholders"] = {"name": TITLE}
            data = dict(configured.data)
    elif source == SOURCE_DHCP:
        monkeypatch.setattr(
            "custom_components.screenbeam.config_flow.async_is_moca_adapter",
            AsyncMock(return_value=True),
        )
        data = DhcpServiceInfo(ip=HOST, hostname="screenbeam", macaddress=MAC.replace(":", ""))

    result = await hass.config_entries.flow.async_init("screenbeam", context=context, data=data)
    assert result["type"] is FlowResultType.FORM
    context = hass.config_entries.flow.async_get(result["flow_id"])["context"]
    assert context.get("title_placeholders") == (
        None if source == SOURCE_USER else {"name": TITLE, "host": HOST}
    )
