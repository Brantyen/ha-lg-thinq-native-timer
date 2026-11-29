"""Experimental native timer actions using the installed official integration."""
import asyncio
import logging
from datetime import timedelta
from pathlib import Path
from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
import voluptuous as vol
from aiohttp import ClientError
from thinqconnect import ThinQAPIException

from homeassistant.const import EVENT_HOMEASSISTANT_STOP, EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.helpers.event import async_track_time_interval

from .confirmation import ConfirmationTracker
from .push import PushRelay
from .resources import cleanup_resources
from .logic import TimerUnsupported, timer_profile, set_payload, cancel_payload, snapshot

DOMAIN = "lg_thinq_native_timer"
_LOGGER = logging.getLogger(__name__)
CONFIG_SCHEMA = vol.Schema({DOMAIN: vol.Schema({})}, extra=vol.ALLOW_EXTRA)
BASE_SCHEMA = vol.Schema({vol.Required("entity_id"): cv.entity_id})

def validate_minutes(value):
    if type(value) is not int or not 1 <= value <= 1440:
        raise vol.Invalid("minutes 必須是 1 到 1440 的整數")
    return value

def resolve_device(hass, entity_id):
    entity = er.async_get(hass).async_get(entity_id)
    if entity is None or entity.platform != "lg_thinq" or not entity.config_entry_id:
        raise ServiceValidationError("請選擇官方 LG ThinQ 整合的除濕機實體。")
    entry = hass.config_entries.async_get_entry(entity.config_entry_id)
    runtime = getattr(entry, "runtime_data", None)
    coordinators = getattr(runtime, "coordinators", {})
    for coordinator in coordinators.values():
        prefix = str(coordinator.unique_id) + "_"
        if entity.unique_id.startswith(prefix):
            device = coordinator.api.device
            if str(device.device_type) != "DEVICE_DEHUMIDIFIER":
                raise ServiceValidationError("此版本僅適用 LG 除濕機。")
            return device.thinq_api, device.device_id
    raise ServiceValidationError("官方 LG ThinQ 連線尚未就緒，或其內部介面已變更；請確認整合載入成功。")

async def async_setup(hass, config):
    locks = {}
    entities = {}
    publishing_push = False

    def changed(device_id, status):
        from homeassistant.components import persistent_notification
        notification_id = DOMAIN + "_" + device_id + "_unconfirmed"
        if status == "confirmed":
            persistent_notification.async_dismiss(hass, notification_id)
        else:
            persistent_notification.async_create(
                hass, "LG API 已接受指令，但背景查詢 5 分鐘後仍未確認。"
                "請在 ThinQ App 確認；程式不會自動重送。",
                title="LG 原生定時：尚未確認", notification_id=notification_id)
        if not publishing_push:
            hass.bus.async_fire(DOMAIN + "_updated", {
                "entity_id": entities.get(device_id), "status": status})

    tracker = ConfirmationTracker(
        lambda coro: hass.async_create_background_task(coro, "LG timer confirmation"),
        changed)

    aliases = {}

    def received_push(device_id, report):
        nonlocal publishing_push
        publishing_push = True
        try:
            tracker.observe(device_id, report["observed"])
        finally:
            publishing_push = False
        hass.bus.async_fire(DOMAIN + "_updated", {
            "entity_ids": aliases.get(device_id, []),
            "confirmation": tracker.status(device_id), **report})

    relay = PushRelay(received_push, snapshot)

    @callback
    def scan_push_sources(_=None):
        coordinators = {}
        registry = er.async_get(hass)
        aliases.clear()
        for entry in hass.config_entries.async_entries("lg_thinq"):
            runtime = getattr(entry, "runtime_data", None)
            registered = er.async_entries_for_config_entry(registry, entry.entry_id)
            for coordinator in getattr(runtime, "coordinators", {}).values():
                device = coordinator.api.device
                if str(device.device_type) != "DEVICE_DEHUMIDIFIER":
                    continue
                key = device.device_id
                coordinators[key] = coordinator
                prefix = str(coordinator.unique_id) + "_"
                aliases[key] = [item.entity_id for item in registered
                                if item.platform == "lg_thinq"
                                and item.unique_id.startswith(prefix)]
        relay.sync(coordinators)

    subscriptions = []

    def start_push():
        if subscriptions:
            return
        scan_push_sources()
        subscriptions.extend([
            async_track_time_interval(hass, scan_push_sources, timedelta(seconds=30)),
            hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, scan_push_sources),
        ])

    def stop_push():
        for unsubscribe in subscriptions:
            unsubscribe()
        subscriptions.clear()
        relay.stop()

    start_push()
    hass.data[DOMAIN] = {"start_push": start_push, "stop_push": stop_push,
                         "yaml": DOMAIN in config}

    @callback
    def stop_tracking(event):
        stop_push()
        tracker.stop()

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop_tracking)
    await hass.http.async_register_static_paths([
        StaticPathConfig("/lg_thinq_native_timer_static",
                         str(Path(__file__).parent / "frontend"), False),
        StaticPathConfig("/lg_thinq_native_timer_card.js",
                         str(Path(__file__).parent / "frontend" / "lg-thinq-timer-card.js"), False)
    ])
    add_extra_js_url(hass, "/lg_thinq_native_timer_card.js?v=0.3.0")

    # frontend depends on Lovelace, so its resource collection is ready here.
    # The automatic URL above is registered before removing redundant entries.
    async def backup_resources(items):
        store = Store(hass, 1, DOMAIN + "_resource_backup")
        previous = await store.async_load() or {"resources": []}
        saved = list(previous.get("resources", []))
        for item in items:
            if item not in saved:
                saved.append(item)
        await store.async_save({"resources": saved})

    try:
        resource_cleanup = await cleanup_resources(hass.data.get("lovelace"), backup_resources)
    except Exception as exc:
        # Resource migration must not disable device controls if storage fails.
        resource_cleanup = {"status": "error", "removed": None}
        _LOGGER.warning("LG timer resource cleanup could not complete (%s)", type(exc).__name__)
    if resource_cleanup["status"] in ("yaml_manual", "error", "unavailable"):
        from homeassistant.components import persistent_notification
        persistent_notification.async_create(
            hass,
            "新版卡片已自動載入。舊資源未能自動清理，請檢查儀表板資源。"
            "若資源由 YAML 管理，請移除本卡片的舊資源項目後重新載入資源。",
            title="LG 原生定時：卡片資源清理",
            notification_id=DOMAIN + "_resource_cleanup")
    else:
        from homeassistant.components import persistent_notification
        persistent_notification.async_dismiss(hass, DOMAIN + "_resource_cleanup")
        if resource_cleanup["removed"]:
            _LOGGER.info("Removed %s redundant LG timer resource entries", resource_cleanup["removed"])

    async def frontend_status(call):
        exists = await hass.async_add_executor_job(
            (Path(__file__).parent / "frontend" / "lg-thinq-timer-card.js").is_file)
        return {"loaded_version": "0.3.0", "frontend_file_exists": exists,
                "resource_url": "/lg_thinq_native_timer_card.js?v=0.3.0",
                "static_registration_completed": True,
                "resource_cleanup": resource_cleanup,
                "push_attached_devices": len(relay.hooks)}

    hass.services.async_register(DOMAIN, "frontend_status", frontend_status,
        schema=vol.Schema({}), supports_response=SupportsResponse.ONLY)

    async def handle(call):
        scan_push_sources()
        api, device_id = resolve_device(hass, call.data["entity_id"])
        lock = locks.setdefault(device_id, asyncio.Lock())
        async with lock:
            try:
                profile = await api.async_get_device_profile(device_id)
                if not isinstance(profile, dict):
                    raise HomeAssistantError("LG 未傳回有效設備設定檔。")
                if call.service == "inspect_timer":
                    report = relay.get(device_id)
                    state = None
                    if not report:
                        state = await api.async_get_device_status(device_id)
                        report = relay.get(device_id)
                        if not report and not isinstance(state, dict):
                            raise HomeAssistantError("LG 未傳回有效設備狀態。")
                    observed = report["observed"] if report else snapshot(state)
                    # Only new reports can confirm an outstanding command.
                    if not report:
                        tracker.observe(device_id, observed)
                    return {
                        "integration_version": "0.3.0",
                        "profile_sleepTimer": timer_profile(profile),
                        "observed": observed,
                        "source": report["source"] if report else "api",
                        "observed_at": report["observed_at"] if report else None,
                        "confirmation": tracker.status(device_id),
                        "note": "有狀態回報不等於允許寫入；請檢查 profile 的 mode 與 value.w。",
                    }
                try:
                    payload = (set_payload(profile, call.data["minutes"])
                               if call.service == "set_timer" else cancel_payload(profile))
                except TimerUnsupported as exc:
                    raise ServiceValidationError(
                        "LG API 未宣告允許此定時操作，未送出指令。"
                        "請執行 inspect_timer 並提供回應。 " + str(exc)
                    ) from exc

                # No local countdown and no power command: submit native timer only.
                started = tracker.clock()
                await api.async_post_device_control(device_id, payload)
                entities[device_id] = call.data["entity_id"]
                tracker.begin(device_id, call.service, call.data.get("minutes"), started)
                async def read_status():
                    report = relay.get(device_id, since=started)
                    if report:
                        return report["observed"]
                    try:
                        state = await asyncio.wait_for(
                            api.async_get_device_status(device_id), timeout=5)
                        # A push received while the API was in flight wins.
                        report = relay.get(device_id, since=started)
                        if report:
                            return report["observed"]
                        return snapshot(state) if isinstance(state, dict) else None
                    except (ThinQAPIException, ClientError, TimeoutError, asyncio.TimeoutError):
                        report = relay.get(device_id, since=started)
                        return report["observed"] if report else None

                observed = await read_status()
                verified = tracker.observe(device_id, observed)
                if not verified:
                    # Backend tracking survives closing the card; never resend control.
                    from homeassistant.components import persistent_notification
                    persistent_notification.async_dismiss(
                        hass, DOMAIN + "_" + device_id + "_unconfirmed")
                    tracker.follow(device_id, read_status, lock)
                    hass.bus.async_fire(DOMAIN + "_updated", {
                        "entity_id": call.data["entity_id"], "status": "pending"})
                return {"accepted_by_api": True, "verified_by_readback": verified,
                        "sent": payload, "observed": observed,
                        "confirmation": tracker.status(device_id)}
            except ThinQAPIException as exc:
                # Do not stringify exception headers or include credentials.
                raise HomeAssistantError(
                    "LG API 拒絕或無法完成操作（代碼 " + str(exc.code) + "）。"
                    "狀態回報並不保證有控制權限；請勿連續重送。"
                ) from exc
            except (ClientError, TimeoutError) as exc:
                raise HomeAssistantError(
                    "LG 連線失敗或逾時。若指令已送出，結果可能未知，請先在 ThinQ App 確認。"
                ) from exc

    hass.services.async_register(
        DOMAIN, "inspect_timer", handle, schema=BASE_SCHEMA,
        supports_response=SupportsResponse.ONLY)
    hass.services.async_register(
        DOMAIN, "set_timer", handle,
        schema=BASE_SCHEMA.extend({vol.Required("minutes"): validate_minutes}),
        supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(
        DOMAIN, "cancel_timer", handle, schema=BASE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL)
    return True

async def async_setup_entry(hass, entry):
    """Actions and frontend are initialized by async_setup for UI and YAML."""
    hass.data[DOMAIN]["start_push"]()
    return True

async def async_unload_entry(hass, entry):
    """Actions are shared with existing YAML setups until the next restart."""
    runtime = hass.data.get(DOMAIN)
    if runtime and not runtime["yaml"]:
        runtime["stop_push"]()
    return True

