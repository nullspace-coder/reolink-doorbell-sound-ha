"""Verified-audio doorbell client: every change is checked byte-for-byte before it is selected."""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import protocol as p
from .adpcm import MAX_BYTES
from .capability import BUILTIN_SOUNDS, EXPLANATION, assess_readback
from .transport import Transport


@dataclass
class Audit:
    """Structured response metadata for diagnosis. Never contains credentials or audio."""

    events: list = field(default_factory=list)
    phase: str = ""

    def note(self, **event) -> None:
        self.events.append({"phase": self.phase, **event})


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class VerifiedDoorbell:
    """One connection to one doorbell. Operations are serialised; the 410 stream needs the link to itself."""

    def __init__(self, transport: Transport, allowlist_extra: Path | None = None, readback_timeout: float = 20):
        self.t = transport
        self.audit = Audit()
        self.allowlist_extra = allowlist_extra
        self.readback_timeout = readback_timeout
        self._lock = asyncio.Lock()

    async def __aenter__(self):
        await self.t.open()
        return self

    async def __aexit__(self, *exc):
        await self.t.close()

    # ------------------------------------------------------------ primitives

    async def command(self, command_id: int, body: str = "") -> str:
        full_id = self.t.next_full_id()
        frame = p.control_frame(command_id, body, full_id, self.t.encrypt)
        data, header_size, payload = await self.t.send(frame, command_id, full_id)
        cmd, message_id, status, event = p.check_response(data, header_size, payload)
        self.audit.note(**event)
        if (cmd, message_id, status) != (command_id, full_id, 200) or payload:
            raise p.ProtocolError("Unexpected control reply or message ID")
        return self.t.decrypt(data, header_size, command_id)

    async def get_cfg(self) -> str:
        cfg = await self.command(p.GET_CFG)
        p.cfg_node(cfg)
        return cfg

    async def readback(self) -> tuple[dict, bytes]:
        """Stream the slot (command 410) and return (metadata incl. sha256, raw ADPCM)."""
        full_id = self.t.next_full_id()
        frame = p.control_frame(p.EXPORT, p.export_xml(), full_id, self.t.encrypt)
        collector = p.ExportCollector(full_id, self.t.decrypt, self.audit.events)
        async with self.t.capture(p.EXPORT) as queue:
            async with asyncio.timeout(self.readback_timeout):
                result = collector.feed(*await self.t.send(frame, p.EXPORT, full_id))
                while result is None:
                    if getattr(queue, "overflow", False):
                        raise p.ProtocolError("Too many export frames")
                    result = collector.feed(*await queue.get())
            if getattr(queue, "overflow", False) or not queue.empty():
                raise p.ProtocolError("Unexpected extra export frames")
        return result

    async def upload(self, info: dict, raw: bytes) -> None:
        self.audit.phase = "create upload"
        await self.command(p.IMPORT, p.import_xml(info))
        self.audit.phase = "write upload chunks"
        for offset in range(0, len(raw), p.CHUNK_SIZE):
            full_id = self.t.next_full_id()
            frame = p.payload_frame(raw[offset : offset + p.CHUNK_SIZE], full_id, self.t.encrypt)
            data, header_size, payload = await self.t.send(frame, p.IMPORT, full_id)
            cmd, reply_id, status, event = p.check_response(data, header_size, payload)
            self.audit.note(**event)
            if (cmd, reply_id, status) != (p.IMPORT, full_id, 200) or payload:
                raise p.ProtocolError("Invalid audio chunk response")
            self.t.decrypt(data, header_size, p.IMPORT)
        self.audit.phase = "commit file replacement"
        await self.command(p.SAVE, p.save_xml(info))

    async def select(self, body: str) -> str:
        self.audit.phase = "select sound"
        await self.command(p.SET_CFG, body)
        selected = await self.get_cfg()
        if not p.same_selection(body, selected):
            raise p.ProtocolError("Selection readback differs from what was requested")
        return selected

    # ------------------------------------------------------------ checks

    async def probe(self) -> tuple[dict, str, dict, bytes]:
        """Read-only V2 preflight. Returns (assessment, cfg, readback metadata, readback bytes)."""
        async with self._lock:
            self.audit.phase = "read-only V2 preflight configuration"
            cfg = await self.get_cfg()
            self.audit.phase = "read-only V2 compatibility check: command 410"
            try:
                metadata, raw = await self.readback()
            except p.ProtocolError as exc:
                return ({"status": "unconfirmed", "supported": False, "readback": "failed", "reason": str(exc),
                         "explanation": EXPLANATION}, cfg, {}, b"")
            return assess_readback(metadata, raw, self.allowlist_extra), cfg, metadata, raw

    async def require_supported(self) -> tuple[dict, str, dict, bytes]:
        assessment, cfg, metadata, raw = await self.probe()
        if assessment.get("supported") is not True:
            raise p.ProtocolError(assessment.get("explanation", EXPLANATION))
        return assessment, cfg, metadata, raw

    async def active(self) -> dict:
        """Read-only snapshot of what the button plays now (never uploads or selects)."""
        async with self._lock:
            self.audit.phase = "active sound: configuration before readback"
            before = await self.get_cfg()
            self.audit.phase = "active sound: authenticated V2 SHA-256 readback"
            metadata, raw = await self.readback()
            self.audit.phase = "active sound: configuration after readback"
            after = await self.get_cfg()
        sel = p.cfg_summary(before)
        if p.cfg_summary(after) != sel:
            return {"status": "changed", "checked_at": now_iso(),
                    "explanation": "The selection changed during the check. Check again."}
        assessment = assess_readback(metadata, raw, self.allowlist_extra)
        if assessment.get("supported") is not True:
            return {"status": "unconfirmed", "checked_at": now_iso(), "reason": assessment.get("reason"),
                    "explanation": "Verified Audio V2 readback could not be confirmed. "
                                   "The active sound cannot be identified."}
        digest = hashlib.sha256(raw).hexdigest()
        base = {"checked_at": now_iso(), "build_id": assessment["build_id"], "selection": sel,
                "readback_semantics": assessment["readback_semantics"], "bytes": len(raw), "sha256": digest}
        if sel["type"] == "custom":
            return base | {"status": "custom", "type": "custom", "id": "uploaded-custom-slot",
                           "audio_identity_verified": True, "explanation": "Uploaded custom sound selected."}
        if assessment["readback_semantics"] == "selected":
            name = BUILTIN_SOUNDS.get(digest)
            if name:
                return base | {"status": "builtin", "type": "firmware-default", "name": name,
                               "audio_identity_verified": True,
                               "explanation": f"Firmware default selected: {name} (SHA-256 matched)."}
            return base | {"status": "builtin", "type": "firmware-default", "audio_identity_verified": False,
                           "explanation": "Firmware default selected; its audio does not match a known built-in "
                                          "sound. Check again."}
        return base | {"status": "builtin", "type": "firmware-default", "audio_identity_verified": False,
                       "explanation": "Firmware default selected. Its exact audio is not verified: this build's "
                                      "readback may return the unused custom slot."}

    # ------------------------------------------------------------ changes

    async def send_verified(self, name: str, raw: bytes, required_build: str | None) -> dict:
        """Upload, commit, read back and compare SHA-256, and only then select the sound."""
        if not 1 <= len(raw) <= MAX_BYTES:
            raise ValueError("Only ADPCM objects of 1–80000 bytes are supported")
        info = p.sound_info(name, raw)
        async with self._lock:
            await self.upload(info, raw)
            self.audit.phase = "verify committed audio bytes"
            actual, returned = await self.readback()
            if required_build is not None:
                assessment = assess_readback(actual, returned, self.allowlist_extra)
                if assessment.get("supported") is not True or assessment.get("build_id") != required_build:
                    raise p.ProtocolError("Committed audio readback no longer confirms the same approved V2 build; "
                                          "selection was not changed")
            if len(returned) != len(raw) or actual["sha256"] != info["sha256"]:
                raise p.ProtocolError("Uploaded bytes differ from what was sent; selection was not changed")
            self.audit.phase = "select verified sound"
            selected = await self.select(p.select_xml(info))
        return {"info": info, "readback": actual, "config": selected}

    async def select_builtin(self) -> str:
        async with self._lock:
            return await self.select(p.select_xml(None))

    async def restore_config(self, cfg: str) -> str:
        async with self._lock:
            return await self.select(p.restore_xml(cfg))


def audit_json(audit: Audit) -> bytes:
    return json.dumps(audit.events, indent=2).encode()
