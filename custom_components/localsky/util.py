"""Small helpers shared across the LocalSky integration."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import MAJOR_VERSION, MINOR_VERSION
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo

from .const import DOMAIN

if TYPE_CHECKING:
    from .coordinator import LocalSkyCoordinator


# How a sub-device names its hub. Home Assistant 2026.8 takes the registry id of
# a device that is already registered; the older pair of identifiers is gone in
# 2027.8. Once the oldest supported release (hacs.json) is 2026.8 or later, only
# the id is left.
_HUB_LINK_BY_ID = (MAJOR_VERSION, MINOR_VERSION) >= (2026, 8)


def descriptor_is_irrigation_only(desc: dict[str, Any]) -> bool:
    """True when a manifest descriptor should be DROPPED on a weather-only install.

    Servers on manifest schema >= 1.3 gate the genuinely irrigation-only
    entities themselves, but 0.7.0 servers blanket-publish everything riding
    snapshot="irrigation". That snapshot ALSO carries entities that are fully
    meaningful without irrigation hardware: the forecast-block scalars (ET0,
    days-since-rain, rain-tomorrow probability, wind-gust forecast, forecast
    source) and the ha_reachable connectivity binary. Dropping by snapshot
    name alone stripped all of those from weather-only installs, the exact
    persona has_irrigation was added for. Keep only descriptors that are
    REALLY irrigation-bound: irrigation snapshot, not forecast-rooted, not
    the connectivity sensor, and not explicitly grouped elsewhere.
    """
    if desc.get("snapshot") != "irrigation":
        return False
    if desc.get("id") == "ha_reachable":
        return False
    group = desc.get("group")
    if group and group != "irrigation":
        return False
    path = desc.get("path") or []
    if path and path[0] == "forecast":
        return False
    return True


def format_base_url(host: str, port: int, use_https: bool = False) -> str:
    """Return an HTTP(S) base URL that handles IPv6 hosts correctly.

    A bare IPv6 address (``::1``, ``fe80::1``) must be wrapped in square
    brackets when used as a URL authority, otherwise the port colon is
    ambiguous with the address colons. IPv4 and hostnames pass through
    unchanged. Already-bracketed input is preserved.
    """
    h = host.strip()
    scheme = "https" if use_https else "http"
    if h.startswith("[") and h.endswith("]"):
        authority = h
    elif ":" in h and not h.startswith("["):
        # Bare IPv6 literal. Drop any zone-id suffix for URL use; the IP
        # itself is enough for routing on a single LAN.
        bare = h.split("%", 1)[0]
        authority = f"[{bare}]"
    else:
        authority = h
    return f"{scheme}://{authority}:{port}"


# Sub-device grouping (Phase F2). LocalSky publishes one "LocalSky" hub device
# plus a sub-device per source group, so HA's device page mirrors LocalSky's
# own Device view (the Music-Assistant-style parity) instead of dumping every
# entity under a single device. The group is the entity's manifest `snapshot`
# ("tempest" | "irrigation" | "forecast"); anything else maps to the hub.
#
# The weather (tempest-snapshot) sub-device is intentionally NOT in this table:
# its name and model are driven by the source LocalSky actually reports
# (Tempest, Ecowitt, the source's config id, ...) so a cloud-only or Ecowitt
# user never gets a "LocalSky Tempest" device they do not own. See
# `_weather_device_label`.
_GROUP_LABELS: dict[str, tuple[str, str]] = {
    "irrigation": ("Irrigation", "Controller"),
    "forecast": ("Forecast", "Forecast service"),
}

# Neutral fallback for the weather sub-device when LocalSky has not reported a
# source label yet (no reading received, or an older server that omits it).
_WEATHER_FALLBACK_NAME = "LocalSky Weather"
_WEATHER_FALLBACK_MODEL = "Weather source"


# Source ids LocalSky reports verbatim (they are config ids, not display
# names) mapped to how the vendor writes them. Anything absent falls through
# to a generic prettifier, so a user's own source id ("back_yard_station")
# still reads as words rather than a slug.
_SOURCE_DISPLAY: dict[str, str] = {
    "open_meteo": "Open-Meteo",
    "met_norway": "Met.no",
    "nws": "NWS",
    "noaa_mrms": "NOAA MRMS",
    "pirate_weather": "Pirate Weather",
    "openweather": "OpenWeather",
    "weatherkit": "WeatherKit",
    "ambient_weather": "Ambient Weather",
    "ecowitt_gw_poll": "Ecowitt",
    "ecowitt_local": "Ecowitt",
    "davis_wll": "Davis WeatherLink",
    "tempest_udp": "Tempest",
    "tempest_ws": "Tempest",
    "lacrosse": "La Crosse",
    "tuya_cloud": "Tuya",
    "yolink": "YoLink",
    "netatmo": "Netatmo",
    "synoptic": "Synoptic",
    "blitzortung": "Blitzortung",
}


def prettify_source_label(label: str) -> str:
    """A source id or label as a human would write it.

    LocalSky's `source_label` is whichever source currently owns current
    conditions, and for non-station sources that is the raw config id
    ("open_meteo"). Rendering that straight into a device name reads like a
    database key, so map the known ids and word-case the rest. Labels that
    already look like names ("Tempest", "Ecowitt") pass through untouched.
    """
    label = label.strip()
    if not label:
        return label
    known = _SOURCE_DISPLAY.get(label.lower())
    if known:
        return known
    if "_" in label or "-" in label:
        return " ".join(w.capitalize() for w in label.replace("-", "_").split("_") if w)
    return label


def _weather_device_label(coordinator: "LocalSkyCoordinator | None") -> tuple[str, str]:
    """(name, model) for the tempest-snapshot sub-device, from the live source.

    LocalSky's tempest snapshot carries `source_label` — the display name of
    the source currently driving current conditions ("Tempest", "Ecowitt", the
    source's config id, "Demo", ...). We surface that so the HA device matches
    the hardware the user actually runs, falling back to a neutral name before
    the first reading arrives or when the field is absent.

    The label follows whoever owns the air temperature, which can change: a
    restart leaves a live station's store empty for up to a minute, so a cloud
    source briefly owns conditions. Registering during that window used to
    freeze the wrong name onto the device forever (and any sensor added later
    inherited it in its entity_id). `async_sync_weather_device_name` re-syncs
    the name whenever the owner changes.
    """
    snapshot = (getattr(coordinator, "data", None) or {}).get("tempest") or {}
    label = snapshot.get("source_label")
    if isinstance(label, str) and label.strip():
        label = prettify_source_label(label)
        return f"LocalSky {label}", f"{label} weather source"
    return _WEATHER_FALLBACK_NAME, _WEATHER_FALLBACK_MODEL


def _entry_base_url(entry: ConfigEntry) -> str:
    return format_base_url(
        entry.data.get("host", ""),
        entry.data.get("port", 8090),
        entry.data.get("use_https", False),
    )


def _hub_fields(
    entry: ConfigEntry, coordinator: "LocalSkyCoordinator | None"
) -> dict[str, Any]:
    info = getattr(coordinator, "info", None) or {}
    return {
        "identifiers": {(DOMAIN, entry.entry_id)},
        "name": "LocalSky",
        "manufacturer": "LocalSky",
        "model": "LocalSky Service",
        "sw_version": info.get("service_version", "unknown"),
        "configuration_url": _entry_base_url(entry),
    }


@callback
def async_register_hub(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: "LocalSkyCoordinator"
) -> None:
    """Register the LocalSky device itself, before the platforms are set up.

    The platforms start in no fixed order and most entities live on a
    sub-device, so the hub used to appear only when one of its own entities
    did, and a sub-device could be linked to a device that was not there yet.
    """
    hub = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, **_hub_fields(entry, coordinator)
    )
    coordinator.hub_device_id = hub.id


def _hub_link(
    entry: ConfigEntry, coordinator: "LocalSkyCoordinator | None"
) -> dict[str, Any]:
    """The DeviceInfo field that puts a sub-device under the hub.

    `async_register_hub` runs before any entity is made, so the hub is there
    to link to in either form.
    """
    if not _HUB_LINK_BY_ID:
        return {"via_device": (DOMAIN, entry.entry_id)}
    hub_id = getattr(coordinator, "hub_device_id", None)
    return {"via_device_id": hub_id} if hub_id else {}


def device_info_for(
    entry: ConfigEntry,
    coordinator: "LocalSkyCoordinator | None",
    group: str | None = None,
) -> DeviceInfo:
    """DeviceInfo for an entity, grouped into a sub-device by `group`.

    `group=None` (or an unknown group) returns the top-level LocalSky hub.
    A known group returns a sub-device linked to the hub, so HA renders
    LocalSky -> {Weather, Irrigation, Forecast}. The weather
    sub-device's name/model follow the source LocalSky reports rather than
    assuming a Tempest station.
    """
    base_url = _entry_base_url(entry)
    if group == "tempest":
        name, model = _weather_device_label(coordinator)
        return DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_tempest")},
            name=name,
            manufacturer="LocalSky",
            model=model,
            **_hub_link(entry, coordinator),
            configuration_url=base_url,
        )
    if not group or group not in _GROUP_LABELS:
        return DeviceInfo(**_hub_fields(entry, coordinator))
    name, model = _GROUP_LABELS[group]
    return DeviceInfo(
        identifiers={(DOMAIN, f"{entry.entry_id}_{group}")},
        name=f"LocalSky {name}",
        manufacturer="LocalSky",
        model=model,
        **_hub_link(entry, coordinator),
        configuration_url=base_url,
    )


@callback
def async_sync_weather_device_name(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: "LocalSkyCoordinator | None",
) -> None:
    """Keep the weather sub-device named after the source that owns conditions.

    DeviceInfo is only read when an entity registers, so the name captured at
    setup time sticks even after the owning source changes. That made a
    restart race visible forever: a live station's store is empty for up to a
    minute after LocalSky restarts, the cloud fill owns conditions during that
    gap, and the device kept that source's name (and any sensor added later
    picked it up in its entity_id). Re-sync on every coordinator update so the
    name follows the real owner.

    A user-set name (`name_by_user`) always wins and is never touched.
    """
    name, model = _weather_device_label(coordinator)
    if name == _WEATHER_FALLBACK_NAME:
        # No reading yet: leave whatever is registered rather than churning
        # the device back to the neutral placeholder on a transient gap.
        return
    registry = dr.async_get(hass)
    # Among this entry's own devices: a lookup by identifier alone is gone in
    # Home Assistant 2027.8.
    identifier = (DOMAIN, f"{entry.entry_id}_tempest")
    device = next(
        (
            device
            for device in dr.async_entries_for_config_entry(registry, entry.entry_id)
            if identifier in device.identifiers
        ),
        None,
    )
    if device is None or device.name_by_user:
        return
    if device.name == name and device.model == model:
        return
    registry.async_update_device(device.id, name=name, model=model)
