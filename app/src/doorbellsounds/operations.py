"""High-level operations: check, send, built-in chime, undo/redo history, backups and retention.

Every change follows the original app's order: V2 preflight -> back up current config and audio ->
upload -> commit -> byte-exact readback -> select -> read the selection back. Failures stop the
operation; nothing is retried or rolled back automatically, and the backup is kept.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hashlib
import json
import logging
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from . import protocol as p
from .adpcm import MAX_BYTES
from .capability import BUILTIN_SOUNDS
from .client import VerifiedDoorbell, audit_json, now_iso
from .config import Config, DoorbellConfig
from .library import Library, atomic_write
from .transport import ReolinkTransport

_LOG = logging.getLogger(__name__)
BACKUP_FORMAT = "d340w-custom-slot-backup-v2"
BUILTIN = "builtin"

TransportFactory = Callable[[DoorbellConfig], object]


class OperationError(RuntimeError):
    pass


class Busy(OperationError):
    pass


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")


class DoorbellState:
    """Files for one doorbell: backups/, history.json, state.json, and an inter-process lock."""

    def __init__(self, data_dir: Path, name: str):
        self.dir = Path(data_dir) / "doorbells" / name
        self.backups = self.dir / "backups"
        self.backups.mkdir(parents=True, exist_ok=True, mode=0o700)

    def read_json(self, name: str, default):
        try:
            return json.loads((self.dir / name).read_text())
        except (OSError, ValueError):
            return default

    def write_json(self, name: str, value) -> None:
        atomic_write(self.dir / name, json.dumps(value, indent=2).encode())

    @property
    def history(self) -> dict:
        return self.read_json("history.json", {"entries": [], "cursor": 0})

    @property
    def state(self) -> dict:
        return self.read_json("state.json", {})

    def update_state(self, **values) -> dict:
        state = self.state | values
        self.write_json("state.json", state)
        return state

    @contextlib.contextmanager
    def lock(self):
        fh = open(self.dir / ".lock", "w")
        try:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Busy("Another operation on this doorbell is in progress") from None
            yield
        finally:
            fh.close()


class Manager:
    def __init__(self, config: Config, transport_factory: TransportFactory | None = None,
                 password_provider: Callable[[DoorbellConfig], str] | None = None):
        self.config = config
        self.library = Library(config.data_dir, config.keep_sources)
        self.password_provider = password_provider or (lambda d: d.resolve_password())
        self.transport_factory = transport_factory or self._reolink
        self._async_locks: dict[str, asyncio.Lock] = {}
        self.listeners: list[Callable[[str, dict], None]] = []  # (doorbell, event) for MQTT/web

    def _reolink(self, d: DoorbellConfig):
        return ReolinkTransport(d.host, d.username, self.password_provider(d), d.port,
                                self.config.allow_untested_reolink_aio, self.config.allow_public_address)

    def state(self, name: str) -> DoorbellState:
        self.config.doorbell(name)
        return DoorbellState(self.config.data_dir, name)

    def emit(self, doorbell: str, event: dict) -> None:
        for listener in list(self.listeners):
            try:
                listener(doorbell, event)
            except Exception:  # pragma: no cover - listeners must not break operations
                _LOG.exception("listener failed")

    @contextlib.asynccontextmanager
    async def session(self, name: str):
        """Exclusive, logged-in connection to one doorbell (in-process lock + file lock)."""
        d = self.config.doorbell(name)
        st = self.state(d.name)
        lock = self._async_locks.setdefault(d.name, asyncio.Lock())
        if lock.locked():
            raise Busy(f"Another operation on '{d.name}' is in progress")
        async with lock:
            with st.lock():
                client = VerifiedDoorbell(self.transport_factory(d), self.config.allowlist_extra,
                                          self.config.readback_timeout)
                async with client:
                    yield client, st

    # ------------------------------------------------------------ read-only

    async def compatibility(self, name: str) -> dict:
        async with self.session(name) as (client, st):
            assessment, cfg, *_ = await client.probe()
        assessment["selection"] = p.cfg_summary(cfg)
        st.update_state(compatibility=assessment | {"checked_at": now_iso()})
        return assessment

    async def check(self, name: str) -> dict:
        async with self.session(name) as (client, st):
            snapshot = await client.active()
        snapshot = self._match_library(snapshot)
        st.update_state(active=snapshot)
        self.emit(name, {"type": "active", "active": snapshot})
        return snapshot

    def _match_library(self, snap: dict) -> dict:
        if snap.get("status") == "custom":
            matches = self.library.by_sha(snap["sha256"])
            if matches:
                snap.update(match="matched", name=" / ".join(m["name"] for m in matches),
                            library_ids=[m["id"] for m in matches])
            else:
                snap.update(match="unmatched", name="Unknown custom sound",
                            explanation="Custom audio is active, but it does not match any library sound.")
        elif snap.get("status") == "builtin":
            snap.setdefault("name", "Built-in chime")
        return snap

    # ------------------------------------------------------------ changes

    async def send(self, name: str, sound_ref: str, dry_run: bool = False, reason: str = "manual") -> dict:
        meta, raw = self.library.raw(sound_ref)
        target = {"type": "custom", "sha256": meta["sha256"], "sound_id": meta["id"], "name": meta["name"],
                  "device_name": meta["device_name"]}
        return await self._change(name, target, raw, dry_run, reason)

    async def builtin(self, name: str, dry_run: bool = False, reason: str = "manual") -> dict:
        return await self._change(name, {"type": BUILTIN, "name": "Built-in chime"}, None, dry_run, reason)

    async def _change(self, name: str, target: dict, raw: bytes | None, dry_run: bool, reason: str,
                      history_mode: str = "push") -> dict:
        self.emit(name, {"type": "busy", "busy": True, "action": target.get("name")})
        try:
            async with self.session(name) as (client, st):
                assessment, cfg, metadata, slot = await client.require_supported()
                current = p.cfg_summary(cfg)
                plan = {"doorbell": name, "build_id": assessment["build_id"], "current": current,
                        "target": target, "reason": reason, "dry_run": dry_run}
                if raw is not None:
                    plan["upload_bytes"] = len(raw)
                if dry_run:
                    return plan | {"status": "dry-run", "message": "Compatibility confirmed; nothing was changed."}

                backup = self._backup(st, cfg, metadata, slot, assessment)
                try:
                    if target["type"] == BUILTIN:
                        selected = await client.select_builtin()
                        result = {"config": selected}
                    else:
                        result = await client.send_verified(target["device_name"], raw, assessment["build_id"])
                        atomic_write(backup / "after-save.json", json.dumps(result["readback"], indent=2).encode())
                    atomic_write(backup / "after-config.xml", result["config"].encode())
                finally:
                    atomic_write(backup / "responses.json", audit_json(client.audit))
                    client.audit.events.clear()

                before = {"type": "custom" if current["type"] == "custom" else BUILTIN,
                          "backup": backup.name, "sha256": metadata.get("sha256"), "file_name": current["fileName"]}
                if before["type"] == "custom":
                    matches = self.library.by_sha(metadata["sha256"])
                    before["name"] = matches[0]["name"] if matches else "Previous custom sound"
                    if matches:
                        before["sound_id"] = matches[0]["id"]
                else:
                    before["name"] = "Built-in chime"
                entry = {"at": now_iso(), "reason": reason, "before": before, "after": target}
                self._record(st, entry, history_mode)
                # Status afterwards: readback with 'selected' semantics now names the built-in chime too.
                with contextlib.suppress(Exception):
                    snapshot = self._match_library(await client.active())
                    st.update_state(active=snapshot)
                    self.emit(name, {"type": "active", "active": snapshot})
        finally:
            self.emit(name, {"type": "busy", "busy": False})
        self._retain(st)
        out = plan | {"status": "ok", "backup": backup.name, "message": f"Doorbell now set to {target['name']}."}
        self.emit(name, {"type": "changed", "result": out})
        return out

    def _backup(self, st: DoorbellState, cfg: str, metadata: dict, raw: bytes, assessment: dict) -> Path:
        # Same rule as the original: refuse to change anything we could not put back.
        if (metadata.get("format") != "adpcm" or not 1 <= len(raw) <= MAX_BYTES
                or metadata.get("bytes") != len(raw) or hashlib.sha256(raw).hexdigest() != metadata.get("sha256")):
            raise OperationError("Existing audio cannot be restored by this client; stopped before upload")
        directory = st.backups / _stamp()
        directory.mkdir(mode=0o700)
        node = p.cfg_node(cfg)
        info = dict(metadata)
        info["configuration_type"] = node.findtext("type")
        info["builtin_match"] = BUILTIN_SOUNDS.get(info["sha256"])
        info["restorable_by_this_client"] = True
        info["export_semantics"] = (
            "custom-slot" if info["configuration_type"] == "custom"
            else "selected-built-in-default" if assessment.get("readback_semantics") == "selected"
            else "custom-slot-if-present-otherwise-embedded-default; not necessarily the active resource")
        atomic_write(directory / "config.xml", cfg.encode())
        atomic_write(directory / "slot.adpcm", raw)
        atomic_write(directory / "slot.json", json.dumps(info, indent=2).encode())
        atomic_write(directory / "interface.json", json.dumps({"interface": BACKUP_FORMAT,
                                                               "build_id": assessment["build_id"]}, indent=2).encode())
        return directory

    def _record(self, st: DoorbellState, entry: dict, mode: str) -> None:
        hist = st.history
        entries, cursor = hist["entries"], hist["cursor"]
        if mode == "push":
            entries = entries[:cursor] + [entry]
            cursor = len(entries)
        elif mode == "undo":
            cursor -= 1
            # The backup taken just before this undo holds the step's "after" audio: keep it for redo.
            if entry["before"].get("sha256") == entries[cursor]["after"].get("sha256"):
                entries[cursor]["after"]["backup"] = entry["before"]["backup"]
        elif mode == "redo":
            cursor += 1
        keep = self.config.history_keep
        if len(entries) > keep:
            drop = len(entries) - keep
            entries, cursor = entries[drop:], max(0, cursor - drop)
        st.write_json("history.json", {"entries": entries, "cursor": cursor})

    def history(self, name: str) -> dict:
        hist = self.state(name).history
        cursor = hist["cursor"]
        return {"entries": hist["entries"], "cursor": cursor,
                "can_undo": cursor > 0, "can_redo": cursor < len(hist["entries"]),
                "undo_target": hist["entries"][cursor - 1]["before"] if cursor > 0 else None,
                "redo_target": hist["entries"][cursor]["after"] if cursor < len(hist["entries"]) else None}

    async def undo(self, name: str, dry_run: bool = False) -> dict:
        info = self.history(name)
        if not info["can_undo"]:
            raise OperationError("Nothing to undo")
        return await self._restore(name, info["undo_target"], dry_run, "undo")

    async def redo(self, name: str, dry_run: bool = False) -> dict:
        info = self.history(name)
        if not info["can_redo"]:
            raise OperationError("Nothing to redo")
        return await self._restore(name, info["redo_target"], dry_run, "redo")

    async def _restore(self, name: str, target: dict, dry_run: bool, mode: str) -> dict:
        if target["type"] == BUILTIN:
            return await self._change(name, {"type": BUILTIN, "name": "Built-in chime"}, None, dry_run, mode, mode)
        raw = None
        if target.get("sound_id"):
            with contextlib.suppress(Exception):
                meta, raw = self.library.raw(target["sound_id"])
                if meta["sha256"] != target["sha256"]:
                    raw = None
        if raw is None and target.get("backup"):
            path = self.state(name).backups / target["backup"] / "slot.adpcm"
            if path.is_file():
                raw = path.read_bytes()
        if raw is None or hashlib.sha256(raw).hexdigest() != target["sha256"]:
            raise OperationError("The audio for that step is no longer available (backup pruned or library deleted)")
        device = target.get("device_name") or target.get("file_name") or "restored-sound"
        restored = {"type": "custom", "sha256": target["sha256"], "name": target.get("name", "Restored sound"),
                    "device_name": device}
        if target.get("sound_id"):
            restored["sound_id"] = target["sound_id"]
        return await self._change(name, restored, raw, dry_run, mode, mode)

    async def restore_backup(self, name: str, backup: str, dry_run: bool = False) -> dict:
        directory = self.state(name).backups / Path(backup).name
        if not (directory / "slot.json").is_file():
            raise OperationError(f"No backup '{backup}'")
        info = json.loads((directory / "slot.json").read_text())
        cfg = p.cfg_summary((directory / "config.xml").read_text())
        if info["configuration_type"] != "custom":
            return await self.builtin(name, dry_run, reason=f"restore {directory.name}")
        raw = (directory / "slot.adpcm").read_bytes()
        target = {"type": "custom", "sha256": info["sha256"], "name": f"Backup {directory.name}",
                  "device_name": cfg["fileName"] or "restored-sound"}
        return await self._change(name, target, raw, dry_run, f"restore {directory.name}")

    def backups(self, name: str) -> list[dict]:
        st = self.state(name)
        out = []
        for d in sorted(st.backups.iterdir(), reverse=True):
            try:
                info = json.loads((d / "slot.json").read_text())
            except (OSError, ValueError):
                continue
            matches = self.library.by_sha(info.get("sha256", ""))
            out.append({"id": d.name, "configuration_type": info.get("configuration_type"),
                        "sha256": info.get("sha256"), "bytes": info.get("bytes"),
                        "name": matches[0]["name"] if matches else info.get("builtin_match")})
        return out

    def _retain(self, st: DoorbellState) -> None:
        """Keep the newest N backups, plus any backup still referenced by undo/redo history."""
        referenced = {e[k].get("backup") for e in st.history["entries"] for k in ("before", "after")}
        dirs = sorted((d for d in st.backups.iterdir() if d.is_dir()), reverse=True)
        for d in dirs[self.config.backups_keep:]:
            if d.name not in referenced:
                shutil.rmtree(d, ignore_errors=True)
