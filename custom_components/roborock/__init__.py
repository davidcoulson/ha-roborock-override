"""The Roborock component."""

import asyncio
from datetime import timedelta
import importlib
import importlib.util
import json
import logging
from pathlib import Path
import sys

from roborock import (
    RoborockException,
    RoborockInvalidCredentials,
    RoborockInvalidUserAgreement,
    RoborockNoUserAgreement,
)
from roborock.data import UserData
from roborock.devices.device import RoborockDevice
from roborock.devices.device_manager import UserParams, create_device_manager
from roborock.map.map_parser import MapParserConfig
from roborock.mqtt.session import MqttSessionUnauthorized

from homeassistant.const import CONF_USERNAME, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.typing import ConfigType
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.loader import (
    BASE_PRELOAD_PLATFORMS,
    DATA_CUSTOM_COMPONENTS,
    DATA_INTEGRATIONS,
    async_get_custom_components,
)

try:
    from homeassistant.helpers.translation import async_invalidate_translations
except ImportError:  # Home Assistant before 2026.11
    from homeassistant.helpers.translation import _async_get_translations_cache

    def async_invalidate_translations(hass: HomeAssistant, integrations: set[str]) -> None:
        """Forget the names read from translations, so the next use reads the files again."""
        data = _async_get_translations_cache(hass).cache_data
        for loaded in data.loaded.values():
            loaded.difference_update(integrations)
        for categories in data.cache.values():
            for components in categories.values():
                for domain in integrations:
                    components.pop(domain, None)

from .const import (
    CONF_BASE_URL,
    CONF_SHOW_BACKGROUND,
    CONF_SHOW_ROOMS,
    CONF_SHOW_WALLS,
    CONF_USER_DATA,
    DEFAULT_DRAWABLES,
    DOMAIN,
    DRAWABLES,
    MAP_SCALE,
    PLATFORMS,
)
from .coordinator import (
    RoborockB01Q7UpdateCoordinator,
    RoborockB01Q10UpdateCoordinator,
    RoborockConfigEntry,
    RoborockCoordinators,
    RoborockDataUpdateCoordinator,
    RoborockDataUpdateCoordinatorA01,
    RoborockDataUpdateCoordinatorB01,
    RoborockWashingMachineUpdateCoordinator,
    RoborockWetDryVacUpdateCoordinator,
)
from .models import get_device_info
from .roborock_storage import CacheStore, async_cleanup_map_storage
from .services import async_setup_services

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
SCAN_INTERVAL = timedelta(seconds=30)

_LOGGER = logging.getLogger(__name__)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the component."""
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: RoborockConfigEntry) -> None:
    """Set up roborock from a config entry."""
    _register_reload_code(hass)
    await async_cleanup_map_storage(hass, entry.entry_id)

    user_data = UserData.from_dict(entry.data[CONF_USER_DATA])
    user_params = UserParams(
        username=entry.data[CONF_USERNAME],
        user_data=user_data,
        base_url=entry.data[CONF_BASE_URL],
    )
    cache = CacheStore(hass, entry.entry_id)

    entry.runtime_data = RoborockCoordinators()

    @callback
    def handle_device_ready(device: RoborockDevice) -> None:
        """Handle a device becoming ready."""
        entry.async_create_background_task(
            hass,
            async_setup_device(hass, entry, device),
            name=f"roborock_device_setup_{device.duid}",
        )

    try:
        device_manager = await create_device_manager(
            user_params,
            cache=cache,
            session=async_get_clientsession(hass),
            map_parser_config=MapParserConfig(
                drawables=[
                    drawable
                    for drawable, default_value in DEFAULT_DRAWABLES.items()
                    if entry.options.get(DRAWABLES, {}).get(drawable, default_value)
                ],
                show_background=entry.options.get(CONF_SHOW_BACKGROUND, False),
                show_rooms=entry.options.get(CONF_SHOW_ROOMS, True),
                show_walls=entry.options.get(CONF_SHOW_WALLS, True),
                map_scale=MAP_SCALE,
            ),
            ready_callback=handle_device_ready,
            mqtt_session_unauthorized_hook=lambda: entry.async_start_reauth(hass),
            prefer_cache=False,
        )
    except RoborockInvalidCredentials as err:
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN,
            translation_key="invalid_credentials",
        ) from err
    except RoborockInvalidUserAgreement as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="invalid_user_agreement",
        ) from err
    except RoborockNoUserAgreement as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="no_user_agreement",
        ) from err
    except MqttSessionUnauthorized as err:
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN,
            translation_key="mqtt_unauthorized",
        ) from err
    except RoborockException as err:
        _LOGGER.debug("Failed to get Roborock home data: %s", err)
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="home_data_fail",
        ) from err

    async def shutdown_roborock(_: Event | None = None) -> None:
        await asyncio.gather(device_manager.close(), cache.flush())

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, shutdown_roborock)
    )
    entry.async_on_unload(shutdown_roborock)

    devices = await device_manager.get_devices()
    _LOGGER.debug("Device manager found %d devices", len(devices))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    _remove_stale_devices(hass, entry, devices)

    _clear_marketplace_restart(hass)

def _is_device_disabled(
    device_registry: dr.DeviceRegistry,
    entry: RoborockConfigEntry,
    device: RoborockDevice,
) -> bool:
    """Check if a device is disabled in the device registry."""
    device_entry = device_registry.async_get_device_by_identifier(
        (DOMAIN, device.duid), entry.entry_id
    )
    return device_entry is not None and device_entry.disabled


def _remove_stale_devices(
    hass: HomeAssistant,
    entry: RoborockConfigEntry,
    devices: list[RoborockDevice],
) -> None:
    """Remove devices from the registry that are no longer in the account."""
    device_map: dict[str, RoborockDevice] = {device.duid: device for device in devices}
    device_registry = dr.async_get(hass)
    device_entries = dr.async_entries_for_config_entry(
        device_registry, config_entry_id=entry.entry_id
    )
    for device in device_entries:
        # Remove any devices that are no longer in the account.
        # The API returns all devices, even if they are offline
        device_duids = {
            identifier[1].replace("_dock", "") for identifier in device.identifiers
        }
        if any(device_duid in device_map for device_duid in device_duids):
            continue
        _LOGGER.info(
            "Removing device: %s because it no longer exists in your account",
            device.name,
        )
        device_registry.async_remove_device(device.id)


async def async_migrate_entry(hass: HomeAssistant, entry: RoborockConfigEntry) -> None:
    """Migrate old configuration entries to the new format."""
    _LOGGER.debug(
        "Migrating configuration from version %s.%s",
        entry.version,
        entry.minor_version,
    )

    # 1->2: Migrate from unique id as email address to unique id as rruid
    if entry.minor_version == 1:
        user_data = UserData.from_dict(entry.data[CONF_USER_DATA])
        _LOGGER.debug("Updating unique id to %s", user_data.rruid)
        hass.config_entries.async_update_entry(
            entry,
            unique_id=user_data.rruid,
            version=1,
            minor_version=2,
        )


async def async_setup_device(
    hass: HomeAssistant,
    entry: RoborockConfigEntry,
    device: RoborockDevice,
) -> None:
    """Set up a single Roborock device and its coordinator."""
    _LOGGER.debug("Device %s is ready, setting it up", device.duid)
    if device.duid in entry.runtime_data:
        return
    device_registry = dr.async_get(hass)
    device_registry.async_get_or_create_from_info(
        config_entry_id=entry.entry_id,
        device_info=get_device_info(device),
    )
    if _is_device_disabled(device_registry, entry, device):
        _LOGGER.debug("Device %s is disabled, skipping setup", device.duid)
        try:
            await device.close()
        except RoborockException as err:
            _LOGGER.warning("Failed to close device %s: %s", device.duid, err)
        return

    _LOGGER.debug("Creating device %s: %s", device.name, device)
    coordinator: (
        RoborockDataUpdateCoordinator
        | RoborockDataUpdateCoordinatorA01
        | RoborockDataUpdateCoordinatorB01
        | RoborockB01Q7UpdateCoordinator
        | RoborockB01Q10UpdateCoordinator
        | None
    ) = None
    if device.v1_properties is not None:
        coordinator = RoborockDataUpdateCoordinator(
            hass, entry, device, device.v1_properties
        )
    elif device.dyad is not None:
        coordinator = RoborockWetDryVacUpdateCoordinator(
            hass, entry, device, device.dyad
        )
    elif device.zeo is not None:
        coordinator = RoborockWashingMachineUpdateCoordinator(
            hass, entry, device, device.zeo
        )
    elif device.b01_q7_properties is not None:
        coordinator = RoborockB01Q7UpdateCoordinator(
            hass, entry, device, device.b01_q7_properties
        )
    elif device.b01_q10_properties is not None:
        coordinator = RoborockB01Q10UpdateCoordinator(
            hass, entry, device, device.b01_q10_properties
        )
    else:
        _LOGGER.warning(
            "Not adding entities for device %s (%s/%s) because its protocol"
            " version %s or category %s is not supported",
            device.duid,
            device.product.name,
            device.product.model,
            device.device_info.pv,
            device.product.category.name,
        )
        try:
            await device.close()
        except RoborockException as err:
            _LOGGER.warning("Failed to close device %s: %s", device.duid, err)
        return

    try:
        await coordinator.async_refresh()
    except RoborockException as err:
        _LOGGER.error(
            "Failed initial attempt to connect to device %s (%s): %s",
            device.name,
            device.duid,
            err,
        )

    entry.runtime_data.add(coordinator)
    async_dispatcher_send(
        hass,
        f"roborock_coordinator_added_{entry.entry_id}",
        coordinator,
    )


async def async_unload_entry(hass: HomeAssistant, entry: RoborockConfigEntry) -> None:
    """Handle removal of an entry."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: RoborockConfigEntry) -> None:
    """Handle removal of an entry."""
    store = CacheStore(hass, entry.entry_id)
    await store.async_remove()


def _import_code(package: str) -> None:
    """Import the new code in the import executor, not the event loop.

    After an unload HA still lists "<domain>.<platform>" as loaded, so it
    would import the new modules in the event loop (and warn about it);
    once they are in sys.modules its own import is a cache hit.
    """
    module = importlib.import_module(package)
    # The new module's list, plus what HA preloads with a package (diagnostics, ...).
    for name in (*module.PLATFORMS, *BASE_PRELOAD_PLATFORMS):
        if importlib.util.find_spec(f"{package}.{name}") is not None:
            importlib.import_module(f"{package}.{name}")


def _forget_code(hass: HomeAssistant, package: str, domain: str) -> None:
    """Drop a package's modules so the next setup imports them from disk again.

    Home Assistant keeps its own copy of each imported integration module
    (hass.data["components"], keyed "<domain>" and "<domain>.<platform>") next
    to sys.modules; both have to go.
    """
    for cache, root in (
        (sys.modules, package),
        (hass.data.get("components", {}), domain),
        (hass.data.get("missing_platforms", {}), domain),
    ):
        for name in [n for n in cache if n == root or n.startswith(root + ".")]:
            del cache[name]
    importlib.invalidate_caches()  # a file added since the last import may not be found


_CODE_VERSION = json.loads((Path(__file__).parent / "manifest.json").read_text())["version"]


def _clear_marketplace_restart(hass: HomeAssistant) -> None:
    """Drop Marketplace's "restart to finish the update" repairs for Roborock.

    Marketplace cannot see reload_code, so they would stay until a restart. Called from
    entry setup, it uses the new code's version even when the old handler did the reload;
    a repair for any other version still waits.
    """
    for (domain, issue_id), issue in list(ir.async_get(hass).issues.items()):
        if (
            domain == "marketplace"
            and issue_id.startswith("restart_required_")
            and issue.issue_domain == DOMAIN
            and issue_id.rsplit("/", 1)[-1].removeprefix("v") == _CODE_VERSION
        ):
            ir.async_delete_issue(hass, domain, issue_id)


def _register_reload_code(hass: HomeAssistant) -> None:
    """Dev: roborock.reload_code loads the Python files from disk without a restart."""

    async def _reload_code(call: ServiceCall) -> None:
        hass.data.pop(DATA_CUSTOM_COMPONENTS, None)  # so the next line scans the folder again
        integration = (await async_get_custom_components(hass)).get(DOMAIN)
        if integration is None:
            raise HomeAssistantError(
                f"{DOMAIN} was not reloaded: Home Assistant does not accept the files on disk; "
                "see the log. The running code is unchanged"
            )
        # Disabled and ignored entries are never set up, so they are not ours to reload.
        entries = hass.config_entries.async_entries(
            DOMAIN, include_ignore=False, include_disabled=False
        )
        for entry in entries:
            if not await hass.config_entries.async_unload(entry.entry_id):
                raise HomeAssistantError(
                    f"{DOMAIN} did not unload; restart Home Assistant instead"
                )
        _forget_code(hass, __name__, DOMAIN)
        # Home Assistant's record lists the files as they were at startup and caches entity
        # names: replaced in one step (others look it up meanwhile).
        hass.data[DATA_INTEGRATIONS][DOMAIN] = integration
        async_invalidate_translations(hass, {DOMAIN})
        try:
            await hass.async_add_import_executor_job(_import_code, __name__)
            component = sys.modules[__name__]
            # async_setup registers the services again with the new code
            await component.async_setup(hass, {})
        except Exception as err:
            # This handler stays registered, so the action works again once the code is fixed.
            raise HomeAssistantError(
                f"{DOMAIN} is unloaded: the new code did not load ({err}). "
                f"Fix it and call {DOMAIN}.reload_code again"
            ) from err
        failed = [
            e.title
            for e in entries
            if not await hass.config_entries.async_setup(e.entry_id)
        ]
        if failed:
            raise HomeAssistantError(
                f"{DOMAIN} did not set up again for {failed}; see the log"
            )

    async_register_admin_service(hass, DOMAIN, "reload_code", _reload_code)
