"""Exercise real setup/service bodies against a small HA boundary double."""
import ast
import asyncio
from datetime import timedelta
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace as NS
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1] / "custom_components/lg_thinq_native_timer"


def load(name):
    spec = importlib.util.spec_from_file_location("setup_" + name, ROOT / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Schema:
    def __init__(self, *_args):
        pass

    def extend(self, *_args):
        return self


class SetupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.events, self.services, self.notifications, self.intervals = [], {}, [], []
        self.status_reads, self.controls = 0, []
        self.device = NS(device_type="DEVICE_DEHUMIDIFIER", device_id="redacted", thinq_api=self)
        self.coordinator = NS(api=NS(device=self.device), unique_id="redacted",
                              handle_update_status=lambda report: None)
        self.entry = NS(entry_id="entry", runtime_data=NS(coordinators={"device": self.coordinator}))
        self.entity = "humidifier.test"
        self.registry_entries = [NS(entity_id=self.entity, platform="lg_thinq", unique_id="redacted_humidity"),
                                 NS(entity_id="switch.power", platform="lg_thinq", unique_id="redacted_power")]
        self.hass = NS(data={},
            bus=NS(async_fire=lambda *a: self.events.append(a), async_listen_once=lambda *a: lambda: None),
            config_entries=NS(async_entries=lambda domain: [self.entry]),
            services=NS(async_register=lambda domain, service, handler, **kw: self.services.update({service: handler})),
            http=NS(async_register_static_paths=self.register_paths),
            async_create_background_task=lambda coro, name: asyncio.create_task(coro))
        components = ModuleType("homeassistant.components")
        components.persistent_notification = NS(
            async_create=lambda *a, **kw: self.notifications.append("create"),
            async_dismiss=lambda *a, **kw: self.notifications.append("dismiss"))
        self.modules = patch.dict(sys.modules, {"homeassistant": ModuleType("homeassistant"),
                                               "homeassistant.components": components})
        self.modules.start()
        confirmation, push, logic = load("confirmation"), load("push"), load("logic")
        async def cleanup(*_args):
            return {"status": "ok", "removed": 0}
        self.namespace = dict(
            asyncio=asyncio, timedelta=timedelta, Path=Path, __file__=str(ROOT / "__init__.py"),
            DOMAIN="lg_thinq_native_timer", ConfirmationTracker=confirmation.ConfirmationTracker,
            PushRelay=push.PushRelay, snapshot=logic.snapshot, timer_profile=logic.timer_profile,
            set_payload=logic.set_payload, cancel_payload=logic.cancel_payload,
            TimerUnsupported=logic.TimerUnsupported,
            callback=lambda fn: fn, add_extra_js_url=lambda *_: None,
            StaticPathConfig=lambda *a: a, cleanup_resources=cleanup,
            EVENT_HOMEASSISTANT_STOP="stop", EVENT_HOMEASSISTANT_STARTED="start",
            async_track_time_interval=lambda hass, fn, period: self.track_interval(fn),
            er=NS(async_get=lambda hass: None,
                  async_entries_for_config_entry=lambda registry, entry_id: self.registry_entries),
            resolve_device=lambda hass, entity: (self, "redacted"),
            vol=NS(Schema=Schema, Required=lambda value: value),
            validate_minutes=lambda value: value, BASE_SCHEMA=Schema(),
            SupportsResponse=NS(ONLY=1, OPTIONAL=2),
            HomeAssistantError=RuntimeError, ServiceValidationError=ValueError,
            ThinQAPIException=type("ThinQAPIException", (Exception,), {}),
            ClientError=type("ClientError", (Exception,), {}))
        tree = ast.parse((ROOT / "__init__.py").read_text())
        functions = [node for node in tree.body if isinstance(node, ast.AsyncFunctionDef)
                     and node.name in ("async_setup", "async_setup_entry", "async_unload_entry")]
        exec(compile(ast.Module(body=functions, type_ignores=[]), str(ROOT / "__init__.py"), "exec"), self.namespace)
        await self.namespace["async_setup"](self.hass, {})

    async def asyncTearDown(self):
        self.hass.data["lg_thinq_native_timer"]["stop_push"]()
        self.modules.stop()

    def track_interval(self, fn):
        self.intervals.append(fn)
        return lambda: self.intervals.remove(fn)

    async def register_paths(self, paths):
        pass

    async def async_get_device_profile(self, device_id):
        return {"property": {"sleepTimer": {
            "relativeHourToStop": {"type": "number", "mode": ["r", "w"]}}}}

    async def async_get_device_status(self, device_id):
        self.status_reads += 1
        return {"sleepTimer": {"relativeStopTimer": "UNSET"}}

    async def async_post_device_control(self, device_id, payload):
        self.controls.append(payload)
        # Push is delivered while the POST is in flight, before tracker.begin.
        self.coordinator.handle_update_status({"sleepTimer": {
            "relativeStopTimer": "SET", "relativeHourToStop": 1, "relativeMinuteToStop": 0}})

    async def test_app_push_is_forwarded_to_all_device_aliases_and_cached(self):
        self.coordinator.handle_update_status({"sleepTimer": {
            "relativeStopTimer": "SET", "relativeHourToStop": 0, "relativeMinuteToStop": 59}})
        event = self.events[-1][1]
        self.assertEqual(event["entity_ids"], [self.entity, "switch.power"])
        self.assertEqual(event["observed"]["remaining_minutes"], 59)
        result = await self.services["inspect_timer"](NS(service="inspect_timer", data={"entity_id": self.entity}))
        self.assertEqual(result["source"], "lg_push")
        self.assertEqual(result["observed"]["timer_state"], "SET")
        self.assertEqual(self.status_reads, 0)

    async def test_push_during_post_confirms_with_one_control_and_no_stale_get(self):
        result = await self.services["set_timer"](NS(service="set_timer", data={"entity_id": self.entity, "minutes": 60}))
        self.assertTrue(result["verified_by_readback"])
        self.assertEqual(len(self.controls), 1)
        self.assertEqual(self.status_reads, 0)
        self.assertIn("dismiss", self.notifications)

    async def test_unload_restores_handler_and_reload_reattaches(self):
        wrapped = self.coordinator.handle_update_status
        await self.namespace["async_unload_entry"](self.hass, None)
        self.assertIsNot(self.coordinator.handle_update_status, wrapped)
        self.assertEqual(self.intervals, [])
        await self.namespace["async_setup_entry"](self.hass, None)
        self.assertEqual(len(self.intervals), 1)
        self.coordinator.handle_update_status({"sleepTimer": {"relativeStopTimer": "UNSET"}})
        self.assertEqual(self.events[-1][1]["observed"]["timer_state"], "UNSET")
