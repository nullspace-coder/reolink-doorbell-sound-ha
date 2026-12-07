"""Local sound library: converted ADPCM sounds with names, tags, optional source audio, import/export."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from . import adpcm
from .audio import AudioOptions, Converted, convert_file

ID_RE = re.compile(r"[0-9a-f]{16}")
TAG_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
EXPORT_FORMAT = "doorbell-sounds-library/1"


class LibraryError(ValueError):
    pass


def atomic_write(path: Path, data: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def device_name(name: str) -> str:
    """The doorbell's fileName: 1–48 of [A-Za-z0-9_-] (the firmware's accepted set in the original app)."""
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-_")[:48]
    if not slug or slug.lower().startswith("verified-") or slug.lower() == "default-audio":
        slug = ("sound-" + slug)[:48].rstrip("-_") or "sound"
    return slug


def _clean_tags(tags) -> list[str]:
    out = []
    for tag in tags or []:
        tag = str(tag).strip().lower()
        if not TAG_RE.fullmatch(tag):
            raise LibraryError(f"Invalid tag '{tag}': use lowercase letters, digits, - or _")
        if tag not in out:
            out.append(tag)
    return out


class Library:
    def __init__(self, root: Path, keep_sources: bool = True):
        self.root = Path(root) / "library"
        self.keep_sources = keep_sources
        self.root.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------ queries

    def list(self) -> list[dict]:
        items = []
        for d in self.root.iterdir():
            if d.is_dir() and ID_RE.fullmatch(d.name) and (d / "meta.json").is_file():
                try:
                    items.append(json.loads((d / "meta.json").read_text()))
                except ValueError:
                    continue
        return sorted(items, key=lambda m: m["name"].lower())

    def get(self, ref: str) -> dict:
        """Find a sound by id, exact name (case-insensitive), or unique id prefix."""
        ref = str(ref).strip()
        items = self.list()
        for m in items:
            if m["id"] == ref or m["name"].lower() == ref.lower():
                return m
        matches = [m for m in items if len(ref) >= 4 and m["id"].startswith(ref.lower())]
        if len(matches) == 1:
            return matches[0]
        raise LibraryError(f"No sound '{ref}' in the library")

    def by_sha(self, sha256: str) -> list[dict]:
        return [m for m in self.list() if m["sha256"] == sha256]

    def by_tag(self, tag: str) -> list[dict]:
        return [m for m in self.list() if tag in m.get("tags", [])]

    def raw(self, ref: str) -> tuple[dict, bytes]:
        meta = self.get(ref)
        data = (self.root / meta["id"] / "sound.adpcm").read_bytes()
        if hashlib.sha256(data).hexdigest() != meta["sha256"] or len(data) != meta["bytes"]:
            raise LibraryError(f"Library object for '{meta['name']}' is corrupt (SHA-256 mismatch)")
        return meta, data

    def source_path(self, ref: str) -> Path | None:
        meta = self.get(ref)
        name = meta.get("source_file")
        path = self.root / meta["id"] / name if name else None
        return path if path and path.is_file() else None

    # ------------------------------------------------------------ changes

    def _check_name(self, name: str, ignore_id: str | None = None) -> str:
        name = " ".join(str(name).split())
        if not 1 <= len(name) <= 64:
            raise LibraryError("Sound names must be 1–64 characters")
        if name.lower() in ("builtin", "built-in", "built-in chime", "default"):
            raise LibraryError("That name is reserved for the firmware's built-in chime")
        for m in self.list():
            if m["name"].lower() == name.lower() and m["id"] != ignore_id:
                raise LibraryError(f"A sound named '{m['name']}' already exists")
        return name

    def add_raw(self, name: str, raw: bytes, *, source: Path | None = None, options: dict | None = None,
                tags=None, origin: str = "file", extra: dict | None = None) -> dict:
        if not 1 <= len(raw) <= adpcm.MAX_BYTES:
            raise LibraryError("ADPCM must be 1–80000 bytes (at most 10 seconds)")
        name = self._check_name(name)
        sha = hashlib.sha256(raw).hexdigest()
        ident = hashlib.sha256(f"{sha}:{name.lower()}".encode()).hexdigest()[:16]
        folder = self.root / ident
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        meta = {
            "id": ident, "name": name, "device_name": device_name(name), "sha256": sha, "bytes": len(raw),
            "seconds": round(adpcm.duration(len(raw)), 3), "added": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "origin": origin, "tags": _clean_tags(tags), "options": options or {}, "source_file": None,
            "peaks": adpcm.peaks(adpcm.decode(raw), 120),
        }
        meta.update(extra or {})
        atomic_write(folder / "sound.adpcm", raw)
        if source and self.keep_sources and Path(source).is_file():
            target = folder / ("source" + Path(source).suffix.lower()[:8])
            shutil.copyfile(source, target)
            meta["source_file"] = target.name
        atomic_write(folder / "meta.json", json.dumps(meta, indent=2).encode())
        return meta

    def add_converted(self, name: str, converted: Converted, source: Path | None = None, tags=None,
                      origin: str = "file", extra: dict | None = None) -> dict:
        return self.add_raw(name, converted.adpcm, source=source, options=converted.options.to_dict(), tags=tags,
                            origin=origin, extra=extra)

    def add_file(self, name: str, source: Path, options: AudioOptions | None = None, tags=None,
                 ffmpeg: str | None = None) -> dict:
        if Path(source).suffix.lower() == ".adpcm":
            return self.add_raw(name, Path(source).read_bytes(), tags=tags, origin="adpcm")
        return self.add_converted(name, convert_file(source, options, ffmpeg), source=source, tags=tags)

    def reprocess(self, ref: str, options: AudioOptions, ffmpeg: str | None = None, new_name: str | None = None) -> dict:
        meta = self.get(ref)
        src = self.source_path(ref)
        if src is None:
            raise LibraryError(f"'{meta['name']}' has no stored source audio to reprocess")
        name = new_name or f"{meta['name']} (v{len([m for m in self.list() if m['name'].startswith(meta['name'])]) + 1})"
        return self.add_converted(name, convert_file(src, options, ffmpeg), source=src, tags=meta.get("tags"))

    def update(self, ref: str, name: str | None = None, tags=None) -> dict:
        meta = self.get(ref)
        if name is not None:
            meta["name"] = self._check_name(name, ignore_id=meta["id"])
            meta["device_name"] = device_name(meta["name"])
        if tags is not None:
            meta["tags"] = _clean_tags(tags)
        atomic_write(self.root / meta["id"] / "meta.json", json.dumps(meta, indent=2).encode())
        return meta

    def delete(self, ref: str) -> dict:
        meta = self.get(ref)
        shutil.rmtree(self.root / meta["id"])
        return meta

    # ------------------------------------------------------------ import / export

    def export_zip(self, refs: list[str] | None = None, include_sources: bool = True) -> bytes:
        items = [self.get(r) for r in refs] if refs else self.list()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("manifest.json", json.dumps({"format": EXPORT_FORMAT, "sounds": items}, indent=2))
            for m in items:
                zf.write(self.root / m["id"] / "sound.adpcm", f"{m['id']}/sound.adpcm")
                src = self.source_path(m["id"])
                if include_sources and src:
                    zf.write(src, f"{m['id']}/{src.name}")
        return buf.getvalue()

    def import_zip(self, data: bytes, on_conflict: str = "rename") -> list[dict]:
        imported = []
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            if sum(i.file_size for i in zf.infolist()) > 500 * 1024 * 1024:
                raise LibraryError("Archive too large")
            manifest = json.loads(zf.read("manifest.json"))
            if manifest.get("format") != EXPORT_FORMAT:
                raise LibraryError("Not a doorbell-sounds library export")
            existing = {m["sha256"] for m in self.list()}
            for m in manifest["sounds"]:
                if not ID_RE.fullmatch(str(m.get("id"))):
                    raise LibraryError("Invalid sound id in archive")
                raw = zf.read(f"{m['id']}/sound.adpcm")
                if hashlib.sha256(raw).hexdigest() != m.get("sha256"):
                    raise LibraryError(f"'{m.get('name')}' failed its SHA-256 check")
                if m["sha256"] in existing and on_conflict == "skip":
                    continue
                name = m["name"]
                n = 2
                while any(x["name"].lower() == name.lower() for x in self.list()):
                    if on_conflict == "skip":
                        break
                    name = f"{m['name']} ({n})"
                    n += 1
                else:
                    with tempfile.TemporaryDirectory() as tmp:
                        src = None
                        if m.get("source_file") and re.fullmatch(r"source\.[a-z0-9]{1,7}", m["source_file"]):
                            try:
                                src = Path(tmp) / m["source_file"]
                                src.write_bytes(zf.read(f"{m['id']}/{m['source_file']}"))
                            except KeyError:
                                src = None
                        extra = {k: m[k] for k in ("tts_text", "tts_engine") if k in m}
                        imported.append(self.add_raw(name, raw, source=src, options=m.get("options"),
                                                     tags=m.get("tags"), origin=m.get("origin", "import"), extra=extra))
        return imported
