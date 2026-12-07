"""Web UI and JSON API (aiohttp). Long doorbell operations run as background jobs the page polls.

Security
- Binds to 127.0.0.1 by default. Set web.token to require a token (header X-Token, ?token= once,
  then an HttpOnly cookie). Behind Home Assistant ingress, list the ingress proxy in trusted_proxies.
- State-changing requests must carry X-Requested-With (blocks cross-site form posts).
- Doorbell passwords are never returned by the API.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import itertools
import json
import logging
import tempfile
import time
from importlib import resources
from pathlib import Path

from aiohttp import web

from . import __version__, adpcm, tts
from .audio import AudioError, AudioOptions, convert_file, preview_wav
from .config import ConfigError
from .library import LibraryError
from .operations import Busy, Manager, OperationError
from .protocol import ProtocolError
from .scheduler import ScheduleError, Scheduler

_LOG = logging.getLogger(__name__)
MAX_UPLOAD = 50 * 1024 * 1024
COOKIE = "dbs_token"
EXPECTED = (AudioError, LibraryError, OperationError, ProtocolError, ConfigError, ScheduleError, ValueError)


class Jobs:
    def __init__(self):
        self.items: dict[str, dict] = {}
        self._ids = itertools.count(1)

    def start(self, label: str, coro) -> dict:
        job_id = str(next(self._ids))
        job = {"id": job_id, "label": label, "status": "running", "started": time.time()}
        self.items[job_id] = job

        async def run():
            try:
                job["result"] = await coro
                job["status"] = "done"
            except Busy as exc:
                job.update(status="error", error=str(exc), busy=True)
            except EXPECTED as exc:
                job.update(status="error", error=str(exc))
            except Exception as exc:
                _LOG.exception("Job %s failed", label)
                job.update(status="error", error=f"{type(exc).__name__}: {exc}")
            finally:
                job["finished"] = time.time()
                self._trim()

        asyncio.create_task(run())
        return job

    def _trim(self) -> None:
        done = [j for j in self.items.values() if j["status"] != "running"]
        for j in sorted(done, key=lambda j: j["started"])[:-50]:
            self.items.pop(j["id"], None)


def _json(data, status: int = 200) -> web.Response:
    return web.json_response(data, status=status, dumps=lambda d: json.dumps(d, default=str))


def _error(message: str, status: int = 400) -> web.Response:
    return _json({"error": message}, status)


def create_app(manager: Manager, scheduler: Scheduler | None = None, mqtt=None) -> web.Application:
    cfg = manager.config.web
    jobs = Jobs()
    scheduler = scheduler or Scheduler(manager)

    @web.middleware
    async def guard(request: web.Request, handler):
        if request.path.startswith("/api/"):
            peer = request.remote or ""
            trusted = peer in cfg.trusted_proxies
            if cfg.token and not trusted:
                supplied = request.headers.get("X-Token") or request.cookies.get(COOKIE) or ""
                if not hmac.compare_digest(supplied, cfg.token):
                    return _error("Unauthorized", 401)
            if request.method not in ("GET", "HEAD") and request.headers.get("X-Requested-With") != "doorbell-sounds":
                return _error("Missing X-Requested-With header", 403)
        try:
            return await handler(request)
        except web.HTTPException:
            raise
        except Busy as exc:
            return _error(str(exc), 409)
        except EXPECTED as exc:
            return _error(str(exc))

    app = web.Application(middlewares=[guard], client_max_size=MAX_UPLOAD + 1024 * 1024)
    routes = web.RouteTableDef()
    static = resources.files(__package__).joinpath("web")

    def library_changed():
        manager.emit("*", {"type": "library"})

    def doorbell_name(request) -> str:
        name = request.match_info["doorbell"]
        manager.config.doorbell(name)
        return name

    async def body(request) -> dict:
        if request.can_read_body:
            data = await request.json()
            if not isinstance(data, dict):
                raise ValueError("JSON object expected")
            return data
        return {}

    # ------------------------------------------------------------ page

    @routes.get("/")
    async def index(request):
        response = web.Response(text=static.joinpath("index.html").read_text(), content_type="text/html")
        token = request.query.get("token")
        if cfg.token and token and hmac.compare_digest(token, cfg.token):
            response.set_cookie(COOKIE, token, httponly=True, samesite="Strict", max_age=86400 * 365)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; media-src 'self' blob: data:; style-src 'self'; "
            "script-src 'self'; connect-src 'self'; frame-ancestors 'self'")
        return response

    @routes.get("/static/{name}")
    async def static_file(request):
        name = request.match_info["name"]
        if name not in ("app.js", "style.css"):
            raise web.HTTPNotFound()
        kind = "application/javascript" if name.endswith(".js") else "text/css"
        return web.Response(text=static.joinpath(name).read_text(), content_type=kind)

    # ------------------------------------------------------------ overview

    @routes.get("/api/state")
    async def state(request):
        doorbells = []
        for name, d in manager.config.doorbells.items():
            st = manager.state(name)
            s = st.state
            doorbells.append(d.public() | {"active": s.get("active"), "compatibility": s.get("compatibility"),
                                           "scheduler": s.get("scheduler"), "history": manager.history(name)})
        return _json({
            "version": __version__, "doorbells": doorbells, "library": manager.library.list(),
            "schedule": manager.config.schedule, "schedule_enabled": scheduler.enabled,
            "schedule_last": {"run": scheduler.last_run, "results": scheduler.last_results},
            "tts_engines": tts.available(manager.config.tts), "mqtt": manager.config.mqtt.enabled,
            "jobs": [j for j in jobs.items.values() if j["status"] == "running"],
        })

    @routes.get("/api/jobs/{id}")
    async def job(request):
        item = jobs.items.get(request.match_info["id"])
        if not item:
            raise web.HTTPNotFound()
        return _json(item)

    # ------------------------------------------------------------ doorbell actions

    @routes.post("/api/doorbells/{doorbell}/{action}")
    async def doorbell_action(request):
        name = doorbell_name(request)
        action = request.match_info["action"]
        data = await body(request)
        dry = bool(data.get("dry_run"))
        if action == "send":
            ref = data.get("sound")
            if not ref:
                raise ValueError("sound is required")
            manager.library.get(ref)
            coro = manager.send(name, ref, dry_run=dry, reason="web")
        elif action == "builtin":
            coro = manager.builtin(name, dry_run=dry, reason="web")
        elif action in ("undo", "redo"):
            coro = getattr(manager, action)(name, dry_run=dry)
        elif action in ("check", "compatibility"):
            coro = getattr(manager, action)(name)
        elif action == "restore":
            coro = manager.restore_backup(name, str(data.get("backup", "")), dry_run=dry)
        else:
            raise web.HTTPNotFound()
        return _json(jobs.start(f"{action} {name}", coro), 202)

    @routes.get("/api/doorbells/{doorbell}/history")
    async def history(request):
        return _json(manager.history(doorbell_name(request)))

    @routes.get("/api/doorbells/{doorbell}/backups")
    async def backups(request):
        return _json(manager.backups(doorbell_name(request)))

    @routes.get("/api/doorbells/{doorbell}/backups/{backup}/preview.wav")
    async def backup_preview(request):
        st = manager.state(doorbell_name(request))
        path = st.backups / Path(request.match_info["backup"]).name / "slot.adpcm"
        if not path.is_file():
            raise web.HTTPNotFound()
        return web.Response(body=preview_wav(path.read_bytes()), content_type="audio/wav")

    # ------------------------------------------------------------ library

    async def read_upload(request) -> tuple[dict, Path | None, tempfile.TemporaryDirectory]:
        reader = await request.multipart()
        fields: dict = {}
        tmp = tempfile.TemporaryDirectory(prefix="dbs-upload-")
        source = None
        async for part in reader:
            if part.name == "file" and part.filename:
                suffix = Path(part.filename).suffix.lower()[:8]
                source = Path(tmp.name) / f"input{suffix}"
                size = 0
                with open(source, "wb") as fh:
                    while chunk := await part.read_chunk(1 << 16):
                        size += len(chunk)
                        if size > MAX_UPLOAD:
                            tmp.cleanup()
                            raise ValueError("Audio files must be at most 50 MiB")
                        fh.write(chunk)
                fields["filename"] = part.filename
            elif part.name:
                fields[part.name] = (await part.text())[:10_000]
        return fields, source, tmp

    def options_from(fields: dict) -> AudioOptions:
        raw = fields.get("options")
        return AudioOptions.from_dict(json.loads(raw) if raw else {})

    def tags_from(fields: dict) -> list[str]:
        return [t for t in str(fields.get("tags", "")).replace(",", " ").split() if t]

    @routes.post("/api/library/preview")
    async def library_preview(request):
        """Convert without saving: returns what the doorbell would play, plus a waveform."""
        fields, source, tmp = await read_upload(request)
        try:
            if source is None:
                raise ValueError("Choose an audio file")
            converted = await asyncio.to_thread(convert_file, source, options_from(fields), manager.config.ffmpeg)
        finally:
            tmp.cleanup()
        return _json({"seconds": converted.seconds, "bytes": len(converted.adpcm),
                      "peaks": adpcm.peaks(adpcm.decode(converted.adpcm), 200),
                      "wav": base64.b64encode(preview_wav(converted.adpcm)).decode()})

    @routes.post("/api/library")
    async def library_add(request):
        fields, source, tmp = await read_upload(request)
        try:
            if source is None:
                raise ValueError("Choose an audio file")
            name = fields.get("name") or Path(fields.get("filename", "sound")).stem
            meta = await asyncio.to_thread(manager.library.add_file, name, source, options_from(fields),
                                           tags_from(fields), manager.config.ffmpeg)
        finally:
            tmp.cleanup()
        library_changed()
        return _json(meta, 201)

    @routes.post("/api/library/tts")
    async def library_tts(request):
        data = await body(request)
        text = str(data.get("text", ""))
        opts = AudioOptions.from_dict(data["options"]) if data.get("options") else None
        converted, engine = await asyncio.to_thread(tts.synthesize, text, manager.config.tts, opts,
                                                    manager.config.ffmpeg, data.get("voice") or None)
        if data.get("preview"):
            return _json({"seconds": converted.seconds, "peaks": adpcm.peaks(adpcm.decode(converted.adpcm), 200),
                          "wav": base64.b64encode(preview_wav(converted.adpcm)).decode(), "engine": engine})
        meta = manager.library.add_converted(data.get("name") or text[:40], converted, tags=data.get("tags"),
                                             origin="tts", extra={"tts_text": text, "tts_engine": engine})
        library_changed()
        return _json(meta, 201)

    @routes.post("/api/library/import")
    async def library_import(request):
        fields, source, tmp = await read_upload(request)
        try:
            if source is None:
                raise ValueError("Choose a library .zip export")
            imported = manager.library.import_zip(source.read_bytes(), fields.get("on_conflict", "rename"))
        finally:
            tmp.cleanup()
        library_changed()
        return _json({"imported": imported}, 201)

    @routes.get("/api/library/export.zip")
    async def library_export(request):
        data = await asyncio.to_thread(manager.library.export_zip, None, request.query.get("sources", "1") == "1")
        return web.Response(body=data, content_type="application/zip",
                            headers={"Content-Disposition": 'attachment; filename="doorbell-sounds-library.zip"'})

    @routes.get("/api/library/{id}/preview.wav")
    async def library_wav(request):
        _, raw = manager.library.raw(request.match_info["id"])
        return web.Response(body=preview_wav(raw), content_type="audio/wav")

    @routes.get("/api/library/{id}/sound.adpcm")
    async def library_adpcm(request):
        meta, raw = manager.library.raw(request.match_info["id"])
        return web.Response(body=raw, content_type="application/octet-stream",
                            headers={"Content-Disposition": f'attachment; filename="{meta["device_name"]}.adpcm"'})

    @routes.patch("/api/library/{id}")
    async def library_update(request):
        data = await body(request)
        tags = data.get("tags")
        if isinstance(tags, str):
            tags = tags.replace(",", " ").split()
        meta = manager.library.update(request.match_info["id"], data.get("name"), tags)
        library_changed()
        return _json(meta)

    @routes.post("/api/library/{id}/reprocess")
    async def library_reprocess(request):
        data = await body(request)
        meta = await asyncio.to_thread(manager.library.reprocess, request.match_info["id"],
                                       AudioOptions.from_dict(data.get("options")), manager.config.ffmpeg,
                                       data.get("name"))
        library_changed()
        return _json(meta, 201)

    @routes.delete("/api/library/{id}")
    async def library_delete(request):
        meta = manager.library.delete(request.match_info["id"])
        library_changed()
        return _json(meta)

    # ------------------------------------------------------------ schedule

    @routes.get("/api/schedule")
    async def schedule_get(request):
        return _json({"schedule": manager.config.schedule, "enabled": scheduler.enabled,
                      "desired": {n: _safe(lambda n=n: scheduler.desired(n)) for n in manager.config.doorbells}})

    @routes.put("/api/schedule")
    async def schedule_put(request):
        data = await body(request)
        scheduler.replace(data.get("schedule", data))
        return _json({"schedule": manager.config.schedule})

    @routes.post("/api/schedule/run")
    async def schedule_run(request):
        data = await body(request)
        if data.get("dry_run"):
            return _json(await scheduler.tick(dry_run=True))
        return _json(jobs.start("schedule", scheduler.tick()), 202)

    @routes.post("/api/schedule/enabled")
    async def schedule_enabled(request):
        data = await body(request)
        scheduler.set_enabled(bool(data.get("enabled")))
        return _json({"enabled": scheduler.enabled})

    app.add_routes(routes)
    return app


def _safe(fn):
    try:
        return fn()
    except Exception as exc:
        return {"error": str(exc)}
