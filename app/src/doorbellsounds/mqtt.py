"""MQTT bridge with Home Assistant discovery.

Per doorbell, Home Assistant gets:
  select  "<Doorbell> sound"        choose a library sound or "Built-in chime" (sends with full verification)
  sensor  "<Doorbell> active sound" last verified readback, with SHA-256 and details as attributes
  sensor  "<Doorbell> last result"  outcome of the most recent operation
  binary_sensor "<Doorbell> busy"
  buttons check / undo / redo
And once: switch "Doorbell sound schedule" (scheduler on/off) and button "Run schedule now".

Topics live under <base_topic>/ ; availability is <base_topic>/status (online/offline, retained LWT).
Plain JSON commands also work: <base_topic>/<doorbell>/command  {"action": "send", "sound": "name"}
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import TYPE_CHECKING

from . import __version__
from .operations import Manager

if TYPE_CHECKING:
    from .scheduler import Scheduler

_LOG = logging.getLogger(__name__)
BUILTIN_OPTION = "Built-in chime"


class MQTTBridge:
    def __init__(self, manager: Manager, scheduler: "Scheduler | None" = None):
        self.m = manager
        self.s = scheduler
        self.cfg = manager.config.mqtt
        self.base = self.cfg.base_topic.rstrip("/")
        self._client = None
        self._queue: asyncio.Queue = asyncio.Queue()
        self._task: asyncio.Task | None = None
        manager.listeners.append(self._on_event)

    # ------------------------------------------------------------ topics

    def t(self, *parts: str) -> str:
        return "/".join([self.base, *parts])

    def _device(self, name: str) -> dict:
        d = self.m.config.doorbells[name]
        return {"identifiers": [f"doorbell_sounds_{name}"], "name": d.label or f"Doorbell {name}",
                "manufacturer": "doorbell-sounds", "model": "D340W verified-audio", "sw_version": __version__}

    def _options(self) -> list[str]:
        return [BUILTIN_OPTION] + [m["name"] for m in self.m.library.list()]

    def discovery(self) -> list[tuple[str, dict]]:
        pre = self.cfg.discovery_prefix
        avail = [{"topic": self.t("status")}]
        msgs = []
        for name in self.m.config.doorbells:
            dev = self._device(name)
            uid = f"doorbell_sounds_{name}"
            common = {"availability": avail, "device": dev}
            msgs += [
                (f"{pre}/select/{uid}_sound/config", common | {
                    "name": "Sound", "unique_id": f"{uid}_sound", "icon": "mdi:bell-ring",
                    "command_topic": self.t(name, "sound", "set"), "state_topic": self.t(name, "sound", "state"),
                    "options": self._options()}),
                (f"{pre}/sensor/{uid}_active/config", common | {
                    "name": "Active sound", "unique_id": f"{uid}_active", "icon": "mdi:music-note",
                    "state_topic": self.t(name, "active"), "value_template": "{{ value_json.name }}",
                    "json_attributes_topic": self.t(name, "active")}),
                (f"{pre}/sensor/{uid}_result/config", common | {
                    "name": "Last result", "unique_id": f"{uid}_result", "icon": "mdi:check-decagram",
                    "state_topic": self.t(name, "result"), "value_template": "{{ value_json.status }}",
                    "json_attributes_topic": self.t(name, "result")}),
                (f"{pre}/binary_sensor/{uid}_busy/config", common | {
                    "name": "Busy", "unique_id": f"{uid}_busy", "device_class": "running",
                    "state_topic": self.t(name, "busy"), "payload_on": "ON", "payload_off": "OFF"}),
            ]
            for action, icon in (("check", "mdi:refresh"), ("undo", "mdi:undo"), ("redo", "mdi:redo")):
                msgs.append((f"{pre}/button/{uid}_{action}/config", common | {
                    "name": action.capitalize(), "unique_id": f"{uid}_{action}", "icon": icon,
                    "command_topic": self.t(name, action)}))
        if self.s is not None:
            dev = {"identifiers": ["doorbell_sounds_service"], "name": "Doorbell sounds",
                   "manufacturer": "doorbell-sounds", "sw_version": __version__}
            msgs += [
                (f"{pre}/switch/doorbell_sounds_schedule/config", {
                    "name": "Schedule", "unique_id": "doorbell_sounds_schedule", "availability": avail,
                    "device": dev, "icon": "mdi:calendar-clock", "command_topic": self.t("schedule", "set"),
                    "state_topic": self.t("schedule", "state")}),
                (f"{pre}/button/doorbell_sounds_schedule_run/config", {
                    "name": "Run schedule now", "unique_id": "doorbell_sounds_schedule_run", "availability": avail,
                    "device": dev, "command_topic": self.t("schedule", "run")}),
            ]
        return msgs

    # ------------------------------------------------------------ publishing

    async def publish(self, topic: str, payload, retain: bool = True) -> None:
        if self._client is None:
            return
        if not isinstance(payload, (str, bytes)):
            payload = json.dumps(payload)
        await self._client.publish(topic, payload, retain=retain)

    async def publish_all(self) -> None:
        for topic, payload in self.discovery():
            await self.publish(topic, payload)
        for name in self.m.config.doorbells:
            st = self.m.state(name).state
            active = st.get("active")
            if active:
                await self._publish_active(name, active)
            await self.publish(self.t(name, "busy"), "OFF")
        if self.s is not None:
            await self.publish(self.t("schedule", "state"), "ON" if self.s.enabled else "OFF")

    async def _publish_active(self, name: str, active: dict) -> None:
        payload = dict(active)
        payload.setdefault("name", payload.get("status", "unknown"))
        await self.publish(self.t(name, "active"), payload)
        option = BUILTIN_OPTION if active.get("status") == "builtin" else active.get("name")
        if option in self._options():
            await self.publish(self.t(name, "sound", "state"), option)

    def _on_event(self, doorbell: str, event: dict) -> None:
        self._queue.put_nowait((doorbell, event))

    async def refresh_library(self) -> None:
        """Republish select options after the library changes."""
        for topic, payload in self.discovery():
            if "/select/" in topic:
                await self.publish(topic, payload)

    # ------------------------------------------------------------ commands

    async def _handle(self, topic: str, payload: str) -> None:
        parts = topic[len(self.base) + 1:].split("/")
        if parts[0] == "schedule" and self.s is not None:
            if parts[1:] == ["set"]:
                self.s.set_enabled(payload.strip().upper() in ("ON", "1", "TRUE"))
                await self.publish(self.t("schedule", "state"), "ON" if self.s.enabled else "OFF")
            elif parts[1:] == ["run"]:
                await self.s.tick()
            return
        name = parts[0]
        if name not in self.m.config.doorbells:
            return
        action = "/".join(parts[1:])
        try:
            if action == "sound/set":
                result = await (self.m.builtin(name, reason="mqtt") if payload == BUILTIN_OPTION
                                else self.m.send(name, payload, reason="mqtt"))
            elif action in ("check", "undo", "redo"):
                result = await getattr(self.m, action)(name)
            elif action == "command":
                cmd = json.loads(payload)
                act = cmd.get("action")
                if act == "send":
                    result = await self.m.send(name, cmd["sound"], dry_run=bool(cmd.get("dry_run")), reason="mqtt")
                elif act == "builtin":
                    result = await self.m.builtin(name, dry_run=bool(cmd.get("dry_run")), reason="mqtt")
                elif act in ("check", "undo", "redo", "compatibility"):
                    result = await getattr(self.m, act)(name)
                else:
                    raise ValueError(f"Unknown action {act!r}")
            else:
                return
            if action != "check":
                await self.publish(self.t(name, "result"), {"status": result.get("status", "ok"), **result}, retain=False)
        except Exception as exc:
            _LOG.warning("MQTT command %s failed: %s", topic, exc)
            await self.publish(self.t(name, "result"), {"status": "error", "error": str(exc)}, retain=False)
            st = self.m.state(name).state.get("active")
            if st:
                await self._publish_active(name, st)  # put the select back to the real state

    # ------------------------------------------------------------ loop

    async def run_forever(self) -> None:
        import aiomqtt

        will = aiomqtt.Will(self.t("status"), "offline", retain=True)
        tls = aiomqtt.TLSParameters() if self.cfg.tls else None
        while True:
            try:
                async with aiomqtt.Client(self.cfg.host, self.cfg.port, username=self.cfg.username,
                                          password=self.cfg.password, will=will, tls_params=tls,
                                          identifier=f"doorbell-sounds-{self.base}") as client:
                    self._client = client
                    await client.subscribe(self.t("+", "sound", "set"))
                    for action in ("check", "undo", "redo", "command"):
                        await client.subscribe(self.t("+", action))
                    await client.subscribe(self.t("schedule", "#"))
                    await client.subscribe(f"{self.cfg.discovery_prefix}/status")
                    await self.publish(self.t("status"), "online")
                    await self.publish_all()
                    events = asyncio.create_task(self._pump_events())
                    watcher = asyncio.create_task(self._watch_library())
                    try:
                        async for message in client.messages:
                            topic = str(message.topic)
                            payload = message.payload.decode(errors="replace") if message.payload else ""
                            if topic == f"{self.cfg.discovery_prefix}/status" and payload == "online":
                                await self.publish_all()  # HA restarted
                            elif topic.startswith(self.base + "/"):
                                asyncio.create_task(self._handle(topic, payload))
                    finally:
                        events.cancel()
                        watcher.cancel()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _LOG.warning("MQTT connection lost (%s); retrying in 15 s", exc)
            finally:
                self._client = None
            await asyncio.sleep(15)

    async def _watch_library(self) -> None:
        """Pick up library changes made outside this process (e.g. the CLI) for the HA select."""
        last = self._options()
        while True:
            await asyncio.sleep(30)
            current = self._options()
            if current != last:
                last = current
                await self.refresh_library()

    async def _pump_events(self) -> None:
        while True:
            doorbell, event = await self._queue.get()
            try:
                if event["type"] == "active":
                    await self._publish_active(doorbell, event["active"])
                elif event["type"] == "busy":
                    await self.publish(self.t(doorbell, "busy"), "ON" if event["busy"] else "OFF")
                elif event["type"] == "library":
                    await self.refresh_library()
            except Exception:  # pragma: no cover
                _LOG.exception("MQTT publish failed")

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self.run_forever(), name="doorbell-mqtt")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
