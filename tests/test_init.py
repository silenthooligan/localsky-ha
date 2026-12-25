"""Entry lifecycle: setup, runtime_data, services, unload, not-ready."""
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.localsky.const import DOMAIN
from custom_components.localsky.coordinator import LocalSkyCoordinator

from .conftest import INFO_OPEN

ENTRY_DATA = {"host": "192.0.2.10", "port": 8090, "use_https": False}

SERVICES = ("run_zone", "stop_zone", "stop_all")


def _entry(uid: str = INFO_OPEN["uuid"]) -> MockConfigEntry:
    return MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, unique_id=uid)


def _patched_network(api_version: str = INFO_OPEN["api_version"]):
    """Silence network I/O while retaining fetch_info's metadata side effect."""
    async def fetch_info(coordinator):
        coordinator.info = {**INFO_OPEN, "api_version": api_version}
        return coordinator.info

    return (
        patch.object(LocalSkyCoordinator, "fetch_info", new=fetch_info),
        patch.object(LocalSkyCoordinator, "fetch_manifest", new=AsyncMock(return_value=None)),
        patch.object(LocalSkyCoordinator, "async_start", new=AsyncMock()),
        patch.object(LocalSkyCoordinator, "async_stop", new=AsyncMock()),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("api_version", ["1.13.0", "2.0.0"])
async def test_setup_populates_runtime_data_and_services(
    hass: HomeAssistant, api_version: str
) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    p1, p2, p3, p4 = _patched_network(api_version)
    with p1, p2, p3, p4:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.LOADED
        assert isinstance(entry.runtime_data, LocalSkyCoordinator)
        assert entry.runtime_data.info["api_version"] == api_version
        for svc in SERVICES:
            assert hass.services.has_service(DOMAIN, svc)


@pytest.mark.asyncio
async def test_devices_hang_under_the_hub_without_retiring_calls(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Every sub-device is linked to the LocalSky device, whichever platform
    started first, and nothing here is on Home Assistant's way out."""
    entry = _entry()
    entry.add_to_hass(hass)
    p1, p2, p3, p4 = _patched_network()
    with p1, p2, p3, p4:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        # A source takes over, which renames the weather device.
        coordinator.async_set_updated_data(
            {"tempest": {"source_label": "Tempest"}, "irrigation": {}, "forecast": {}}
        )
        await hass.async_block_till_done()

    registry = dr.async_get(hass)
    devices = {
        next(iter(device.identifiers))[1]: device
        for device in dr.async_entries_for_config_entry(registry, entry.entry_id)
    }
    hub = devices.pop(entry.entry_id)
    assert hub.via_device_id is None
    assert hub.sw_version == INFO_OPEN["service_version"]
    assert devices, "the weather device is there"
    assert {device.via_device_id for device in devices.values()} == {hub.id}
    assert devices[f"{entry.entry_id}_tempest"].name == "LocalSky Tempest"
    retiring = [
        record.getMessage()
        for record in caplog.records
        if "localsky" in record.getMessage() and "will stop working" in record.getMessage()
    ]
    assert retiring == []


@pytest.mark.asyncio
async def test_unload_stops_coordinator_and_drops_services(hass: HomeAssistant) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    p1, p2, p3, p4 = _patched_network()
    with p1, p2, p3, p4:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.NOT_LOADED
        coordinator.async_stop.assert_awaited()
        for svc in SERVICES:
            assert not hass.services.has_service(DOMAIN, svc)


@pytest.mark.asyncio
async def test_services_survive_until_last_entry_unloads(hass: HomeAssistant) -> None:
    first = _entry()
    second = _entry(uid="99999999-2222-4333-8444-555555555555")
    first.add_to_hass(hass)
    second.add_to_hass(hass)
    p1, p2, p3, p4 = _patched_network()
    with p1, p2, p3, p4:
        # Setting up the first entry loads the component, which sets up
        # every registered entry of the domain, including the second.
        assert await hass.config_entries.async_setup(first.entry_id)
        await hass.async_block_till_done()
        assert second.state is ConfigEntryState.LOADED

        assert await hass.config_entries.async_unload(first.entry_id)
        await hass.async_block_till_done()
        # One LocalSky still loaded: services must remain callable.
        for svc in SERVICES:
            assert hass.services.has_service(DOMAIN, svc)

        assert await hass.config_entries.async_unload(second.entry_id)
        await hass.async_block_till_done()
        for svc in SERVICES:
            assert not hass.services.has_service(DOMAIN, svc)


@pytest.mark.asyncio
async def test_unreachable_server_defers_setup(hass: HomeAssistant) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    with patch.object(
        LocalSkyCoordinator,
        "fetch_info",
        new=AsyncMock(side_effect=OSError("connection refused")),
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY


@pytest.mark.asyncio
@pytest.mark.parametrize("api_version", ["3.0.0", "99.0.0"])
async def test_newer_api_major_refuses_setup_before_starting_coordinator(
    hass: HomeAssistant, api_version: str, caplog
) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    p1, p2, p3, p4 = _patched_network(api_version)
    with p1, p2, p3 as start, p4:
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        start.assert_not_awaited()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert f"speaks API v{api_version}" in caplog.text
    assert "Update the LocalSky integration" in caplog.text
    for svc in SERVICES:
        assert not hass.services.has_service(DOMAIN, svc)
