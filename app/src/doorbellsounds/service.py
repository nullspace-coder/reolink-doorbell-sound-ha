"""Long-running service: web UI + scheduler + MQTT bridge in one asyncio loop."""

from __future__ import annotations

import asyncio
import logging
import signal

from aiohttp import web

from .config import Config
from .operations import Manager
from .scheduler import Scheduler
from .web import create_app

_LOG = logging.getLogger(__name__)


async def serve(cfg: Config, host: str | None = None, port: int | None = None,
                scheduler_on: bool = True, mqtt_on: bool = True) -> None:
    # A service can't prompt, so every doorbell needs a stored/secret password.
    manager = Manager(cfg, password_provider=lambda d: d.resolve_password(interactive=False))
    scheduler = Scheduler(manager)
    bridge = None
    if mqtt_on and cfg.mqtt.enabled:
        from .mqtt import MQTTBridge

        bridge = MQTTBridge(manager, scheduler)
        bridge.start()
    if scheduler_on:
        scheduler.start()

    app = create_app(manager, scheduler, bridge)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host or cfg.web.host, port or cfg.web.port)
    await site.start()
    _LOG.warning("Doorbell Sounds web UI on http://%s:%s/", host or cfg.web.host, port or cfg.web.port)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover
            pass
    await stop.wait()
    await scheduler.stop()
    if bridge:
        await bridge.stop()
    await runner.cleanup()
