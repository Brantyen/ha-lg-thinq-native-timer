"""Relay raw timer reports before the official SDK discards unmapped fields.

This narrow adapter wraps only each dehumidifier coordinator instance, never
the MQTT client or a global class. The official handler runs unchanged first.
"""
from copy import deepcopy
import logging
import time

_LOGGER = logging.getLogger(__name__)
_FIELDS = ("relativeHourToStop", "relativeMinuteToStop", "relativeStopTimer")


class PushRelay:
    def __init__(self, publish, snapshot, clock=time.monotonic, wall_clock=time.time):
        self.publish = publish
        self.snapshot = snapshot
        self.clock = clock
        self.wall_clock = wall_clock
        self.hooks = {}
        self.reports = {}
        self.revision = 0

    def sync(self, coordinators):
        """Restore replaced/unloaded instances, then attach ready instances."""
        for key, binding in list(self.hooks.items()):
            if coordinators.get(key) is not binding[0]:
                self._detach(key)
                self.reports.pop(key, None)
        for key, coordinator in coordinators.items():
            if key in self.hooks:
                continue
            original = getattr(coordinator, "handle_update_status", None)
            if not callable(original) or not hasattr(coordinator, "__dict__"):
                continue
            had_instance = "handle_update_status" in vars(coordinator)

            def wrapped(status, *args, _original=original, _key=key, **kwargs):
                # Copy only timer data; retain no account IDs or other reports.
                timer = status.get("sleepTimer") if isinstance(status, dict) else None
                timer = deepcopy(timer) if isinstance(timer, dict) else None
                result = _original(status, *args, **kwargs)
                try:
                    self.receive(_key, timer)
                except Exception:
                    # Relay failures must never break official entity updates.
                    _LOGGER.exception("Unable to relay LG timer report")
                return result

            try:
                coordinator.handle_update_status = wrapped
            except (AttributeError, TypeError):
                continue
            self.hooks[key] = (coordinator, original, wrapped, had_instance)

    def receive(self, key, timer):
        if not isinstance(timer, dict):
            return
        patch = {k: v for k, v in timer.items() if k in _FIELDS
                 and (v is None or type(v) in (int, str))}
        if not patch:
            return
        old = self.reports.get(key)
        merged = dict(old["observed"]["sleepTimer"]) if old else {}
        flag = patch.get("relativeStopTimer")
        if flag == "UNSET" or (flag == "SET" and merged.get("relativeStopTimer") != "SET"):
            merged = {}
        merged.update(patch)
        if flag == "UNSET":
            merged = {"relativeStopTimer": "UNSET"}
        self.revision += 1
        self.reports[key] = {
            "observed": self.snapshot({"sleepTimer": merged}),
            "observed_at": self.wall_clock() * 1000,
            "received": self.clock(), "revision": self.revision,
            "source": "lg_push",
        }
        self.publish(key, self.get(key))

    def get(self, key, since=None, max_age=300):
        report = self.reports.get(key)
        if (not report or self.clock() - report["received"] > max_age
                or (since is not None and report["received"] < since)):
            return None
        return deepcopy({k: v for k, v in report.items() if k != "received"})

    def _detach(self, key):
        coordinator, original, wrapped, had_instance = self.hooks.pop(key)
        if getattr(coordinator, "handle_update_status", None) is wrapped:
            if had_instance:
                coordinator.handle_update_status = original
            else:
                del coordinator.handle_update_status

    def stop(self):
        for key in list(self.hooks):
            self._detach(key)
        self.reports.clear()
