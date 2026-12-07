"""doorbell-sounds command line.

Every command accepts --json for machine-readable output. Commands that change the doorbell accept
--dry-run: connect, confirm the approved verified-audio firmware, and report the plan without changing
anything.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path

from . import __version__, tts
from .audio import AudioError, AudioOptions, convert_file, preview_wav
from .config import ConfigError, DoorbellConfig, NAME_RE, load
from .library import LibraryError
from .operations import Manager, OperationError
from .protocol import ProtocolError
from .scheduler import ScheduleError, Scheduler

EXIT_ERROR, EXIT_BLOCKED = 1, 2


def add_audio_options(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("sound shaping")
    g.add_argument("--start", type=float, default=0.0, help="start position in the source, seconds")
    g.add_argument("--duration", type=float, default=10.0, help="length to keep, at most 10 s")
    g.add_argument("--fade-in", type=float, default=0.0)
    g.add_argument("--fade-out", type=float, default=0.2)
    g.add_argument("--gain", type=float, default=0.0, dest="gain_db", help="gain in dB")
    g.add_argument("--normalize", choices=["off", "peak", "loudness"], default="off")
    g.add_argument("--target-peak", type=float, default=-1.0, dest="target_peak_db")
    g.add_argument("--target-lufs", type=float, default=-14.0)
    g.add_argument("--eq", choices=["off", "doorbell", "voice", "bright"], default="off")
    g.add_argument("--highpass", type=float, dest="highpass_hz")
    g.add_argument("--lowpass", type=float, dest="lowpass_hz")
    g.add_argument("--compress", action="store_true")
    g.add_argument("--trim-silence", action="store_true")
    g.add_argument("--filter", action="append", default=[], dest="extra_filters", help="extra FFmpeg audio filter")


def audio_options(args) -> AudioOptions:
    keys = AudioOptions.__dataclass_fields__
    opts = AudioOptions(**{k: getattr(args, k) for k in keys if hasattr(args, k)})
    opts.validate()
    return opts


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="doorbell-sounds", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("-c", "--config", type=Path, help="config file (default ~/.config/doorbell-sounds/config.yaml)")
    p.add_argument("-d", "--doorbell", help="doorbell name (needed when several are configured)")
    p.add_argument("--json", action="store_true", help="JSON output")
    p.add_argument("-v", "--verbose", action="count", default=0)
    sub = p.add_subparsers(dest="cmd", required=True)

    db = sub.add_parser("doorbell", help="manage configured doorbells").add_subparsers(dest="sub", required=True)
    a = db.add_parser("add", help="add or update a doorbell")
    a.add_argument("name")
    a.add_argument("--host", required=True)
    a.add_argument("--username", default="admin")
    a.add_argument("--port", type=int, default=9000)
    a.add_argument("--label")
    a.add_argument("--password-file")
    a.add_argument("--password-env")
    a.add_argument("--store-password", action="store_true", help="prompt and store the password in the config (0600)")
    db.add_parser("list")
    r = db.add_parser("remove")
    r.add_argument("name")

    sub.add_parser("check", help="read back what the doorbell plays now (read-only)")
    sub.add_parser("compat", help="confirm the approved verified-audio firmware (read-only)")

    s = sub.add_parser("send", help="send a library sound or an audio file to the doorbell")
    s.add_argument("sound", help="library sound name/id, or a path to an audio file")
    s.add_argument("--name", help="library name when sending a file")
    s.add_argument("--tags", default="")
    s.add_argument("--dry-run", action="store_true")
    add_audio_options(s)

    b = sub.add_parser("builtin", help="switch back to the firmware's built-in chime")
    b.add_argument("--dry-run", action="store_true")
    for name in ("undo", "redo"):
        u = sub.add_parser(name, help=f"{name} the last change from this computer")
        u.add_argument("--dry-run", action="store_true")
    sub.add_parser("history", help="show the change history")
    bk = sub.add_parser("backups", help="list backups, or restore one").add_subparsers(dest="sub", required=True)
    bk.add_parser("list")
    br = bk.add_parser("restore")
    br.add_argument("backup")
    br.add_argument("--dry-run", action="store_true")

    conv = sub.add_parser("convert", help="convert audio offline (no doorbell, no library)")
    conv.add_argument("source", type=Path)
    conv.add_argument("-o", "--output", type=Path, help="write .adpcm (default: next to the source)")
    conv.add_argument("--preview", type=Path, help="also write a .wav of what the doorbell will play")
    add_audio_options(conv)

    lib = sub.add_parser("library", help="manage the sound library").add_subparsers(dest="sub", required=True)
    la = lib.add_parser("add")
    la.add_argument("source", type=Path, help="audio file, or a raw .adpcm already in doorbell format")
    la.add_argument("--name")
    la.add_argument("--tags", default="")
    add_audio_options(la)
    ls = lib.add_parser("list")
    ls.add_argument("--tag")
    lr = lib.add_parser("rename")
    lr.add_argument("sound")
    lr.add_argument("new_name")
    lt = lib.add_parser("tag")
    lt.add_argument("sound")
    lt.add_argument("tags", nargs="*")
    lrm = lib.add_parser("remove")
    lrm.add_argument("sound")
    lp = lib.add_parser("preview", help="write the doorbell-accurate WAV of a sound")
    lp.add_argument("sound")
    lp.add_argument("-o", "--output", type=Path, required=True)
    lre = lib.add_parser("reprocess", help="re-convert from the stored source with new options")
    lre.add_argument("sound")
    lre.add_argument("--name")
    add_audio_options(lre)
    le = lib.add_parser("export")
    le.add_argument("output", type=Path)
    le.add_argument("--no-sources", action="store_true")
    li = lib.add_parser("import")
    li.add_argument("archive", type=Path)
    li.add_argument("--on-conflict", choices=["rename", "skip"], default="rename")

    t = sub.add_parser("tts", help="make a spoken chime")
    t.add_argument("text")
    t.add_argument("--name")
    t.add_argument("--tags", default="")
    t.add_argument("--voice")
    t.add_argument("--preview", type=Path, help="write a WAV preview instead of saving")
    t.add_argument("--send", action="store_true", help="send to the doorbell after saving")

    sc = sub.add_parser("schedule", help="seasonal rules").add_subparsers(dest="sub", required=True)
    sc.add_parser("show")
    sc.add_parser("check", help="validate rules and show what each doorbell should play now")
    sr = sc.add_parser("run", help="apply the schedule once")
    sr.add_argument("--dry-run", action="store_true")
    sc.add_parser("enable")
    sc.add_parser("disable")

    sv = sub.add_parser("serve", help="run the web UI, scheduler and MQTT bridge")
    sv.add_argument("--host")
    sv.add_argument("--port", type=int)
    sv.add_argument("--no-scheduler", action="store_true")
    sv.add_argument("--no-mqtt", action="store_true")
    return p


class Output:
    def __init__(self, as_json: bool):
        self.as_json = as_json

    def __call__(self, data, text: str | None = None) -> None:
        if self.as_json:
            print(json.dumps(data, indent=2, default=str))
        else:
            print(text if text is not None else _pretty(data))


def _pretty(data) -> str:
    if isinstance(data, dict):
        if "message" in data:
            return data["message"]
        return "\n".join(f"{k}: {v}" for k, v in data.items() if not isinstance(v, (dict, list)))
    return str(data)


def _tags(text: str) -> list[str]:
    return [t for t in text.replace(",", " ").split() if t]


def _active_text(a: dict) -> str:
    lines = [f"{a.get('name') or a.get('status')}", f"  {a.get('explanation', '')}"]
    if a.get("sha256"):
        lines.append(f"  SHA-256 {a['sha256']}  ({a.get('bytes')} bytes)")
    return "\n".join(lines)


async def run(args, out: Output) -> int:
    cfg = load(args.config)
    m = Manager(cfg)
    name = cfg.doorbell(args.doorbell).name if args.cmd in (
        "check", "compat", "send", "builtin", "undo", "redo", "history", "backups") else None

    if args.cmd == "doorbell":
        if args.sub == "list":
            out([d.public() for d in cfg.doorbells.values()],
                "\n".join(f"{d.name}: {d.username}@{d.host}:{d.port}" for d in cfg.doorbells.values()) or "None configured")
        elif args.sub == "add":
            if not NAME_RE.fullmatch(args.name):
                raise ConfigError("Doorbell names are lowercase letters, digits, - or _")
            d = DoorbellConfig(args.name, args.host, args.username, args.port, label=args.label,
                               password_file=args.password_file, password_env=args.password_env)
            if args.store_password:
                import getpass
                d.password = getpass.getpass(f"Password for {args.username}@{args.host}: ")
            cfg.doorbells[args.name] = d
            cfg.save()
            out(d.public(), f"Saved doorbell '{args.name}' to {cfg.path}")
        elif args.sub == "remove":
            cfg.doorbell(args.name)
            del cfg.doorbells[args.name]
            cfg.save()
            out({"removed": args.name}, f"Removed '{args.name}' (its backups stay in {cfg.data_dir})")
        return 0

    if args.cmd == "check":
        a = await m.check(name)
        out(a, _active_text(a))
        return 0
    if args.cmd == "compat":
        a = await m.compatibility(name)
        out(a, ("Verified-audio firmware found, build " + a["build_id"]) if a.get("supported")
            else f"Not supported: {a.get('reason') or a.get('explanation')}")
        return 0 if a.get("supported") else EXIT_BLOCKED
    if args.cmd == "send":
        ref = args.sound
        if Path(ref).is_file():
            meta = m.library.add_file(args.name or Path(ref).stem, Path(ref), audio_options(args), _tags(args.tags),
                                      cfg.ffmpeg)
            if not args.json:
                print(f"Added '{meta['name']}' to the library ({meta['seconds']} s)")
            ref = meta["id"]
        if not args.json and not args.dry_run:
            print("Sending… don't press the doorbell until this finishes.", file=sys.stderr)
        out(await m.send(name, ref, dry_run=args.dry_run, reason="cli"))
        return 0
    if args.cmd == "builtin":
        out(await m.builtin(name, dry_run=args.dry_run, reason="cli"))
        return 0
    if args.cmd in ("undo", "redo"):
        out(await getattr(m, args.cmd)(name, dry_run=args.dry_run))
        return 0
    if args.cmd == "history":
        h = m.history(name)
        lines = [f"{'>' if i == h['cursor'] - 1 else ' '} {e['at']}  {e['before']['name']} -> {e['after']['name']}  ({e['reason']})"
                 for i, e in enumerate(h["entries"])]
        out(h, "\n".join(lines) or "No changes yet.")
        return 0
    if args.cmd == "backups":
        if args.sub == "list":
            items = m.backups(name)
            out(items, "\n".join(f"{b['id']}  {b['configuration_type']:<7} {b['name'] or ''}" for b in items) or "No backups")
        else:
            out(await m.restore_backup(name, args.backup, args.dry_run))
        return 0

    if args.cmd == "convert":
        conv = convert_file(args.source, audio_options(args), cfg.ffmpeg)
        target = args.output or args.source.with_suffix(".adpcm")
        target.write_bytes(conv.adpcm)
        if args.preview:
            args.preview.write_bytes(preview_wav(conv.adpcm))
        import hashlib
        out({"output": str(target), "bytes": len(conv.adpcm), "seconds": conv.seconds,
             "sha256": hashlib.sha256(conv.adpcm).hexdigest()},
            f"Wrote {target} ({len(conv.adpcm)} bytes, {conv.seconds:.2f} s)")
        return 0

    if args.cmd == "library":
        lib = m.library
        if args.sub == "add":
            meta = lib.add_file(args.name or args.source.stem, args.source, audio_options(args), _tags(args.tags), cfg.ffmpeg)
            out(meta, f"Added '{meta['name']}' ({meta['seconds']} s, id {meta['id']})")
        elif args.sub == "list":
            items = lib.by_tag(args.tag) if args.tag else lib.list()
            out(items, "\n".join(f"{s['id']}  {s['seconds']:>5.2f}s  {s['name']}  {' '.join('#' + t for t in s['tags'])}"
                                 for s in items) or "Library is empty")
        elif args.sub == "rename":
            out(lib.update(args.sound, name=args.new_name), "Renamed")
        elif args.sub == "tag":
            out(lib.update(args.sound, tags=args.tags), "Tags updated")
        elif args.sub == "remove":
            meta = lib.delete(args.sound)
            out(meta, f"Removed '{meta['name']}' from the library (the doorbell is unchanged)")
        elif args.sub == "preview":
            _, raw = lib.raw(args.sound)
            args.output.write_bytes(preview_wav(raw))
            out({"output": str(args.output)}, f"Wrote {args.output}")
        elif args.sub == "reprocess":
            meta = lib.reprocess(args.sound, audio_options(args), cfg.ffmpeg, args.name)
            out(meta, f"Added '{meta['name']}'")
        elif args.sub == "export":
            args.output.write_bytes(lib.export_zip(None, not args.no_sources))
            out({"output": str(args.output)}, f"Exported to {args.output}")
        elif args.sub == "import":
            items = lib.import_zip(args.archive.read_bytes(), args.on_conflict)
            out(items, f"Imported {len(items)} sound(s)")
        return 0

    if args.cmd == "tts":
        conv, engine = tts.synthesize(args.text, cfg.tts, None, cfg.ffmpeg, args.voice)
        if args.preview:
            args.preview.write_bytes(preview_wav(conv.adpcm))
            out({"output": str(args.preview), "engine": engine}, f"Wrote {args.preview} ({engine})")
            return 0
        meta = m.library.add_converted(args.name or args.text[:40], conv, tags=_tags(args.tags), origin="tts",
                                       extra={"tts_text": args.text, "tts_engine": engine})
        if not args.json:
            print(f"Added '{meta['name']}' ({engine}, {meta['seconds']} s)")
        if args.send:
            out(await m.send(cfg.doorbell(args.doorbell).name, meta["id"], reason="cli"))
        elif args.json:
            out(meta)
        return 0

    if args.cmd == "schedule":
        s = Scheduler(m)
        if args.sub == "show":
            out(cfg.schedule, json.dumps(cfg.schedule, indent=2) if cfg.schedule else "No schedule configured")
        elif args.sub == "check":
            result = {n: s.desired(n) for n in cfg.doorbells}
            out(result, "\n".join(f"{n}: {t['name'] + ' (' + t['rule'] + ')' if t else 'no rule active'}"
                                  for n, t in result.items()))
        elif args.sub == "run":
            r = await s.tick(dry_run=args.dry_run)
            out(r, "\n".join(f"{n}: {v['status']}" + (f" -> {v['target']['name']}" if v.get("target") else "")
                             + (f" ({v['error']})" if v.get("error") else "") for n, v in r.items() if isinstance(v, dict)) or str(r))
        else:
            s.set_enabled(args.sub == "enable")
            out({"enabled": s.enabled}, f"Schedule {'enabled' if s.enabled else 'disabled'}")
        return 0

    if args.cmd == "serve":
        from .service import serve
        await serve(cfg, args.host, args.port, not args.no_scheduler, not args.no_mqtt)
        return 0
    return EXIT_ERROR


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=[logging.WARNING, logging.INFO, logging.DEBUG][min(args.verbose, 2)],
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    out = Output(args.json)
    try:
        return asyncio.run(run(args, out))
    except KeyboardInterrupt:
        print("Cancelled; no automatic retry was attempted.", file=sys.stderr)
        return 130
    except ProtocolError as exc:
        msg = f"Stopped: {exc}. No retry or automatic rollback was attempted; the backup was kept."
        out({"status": "blocked", "error": str(exc)}) if args.json else print(msg, file=sys.stderr)
        return EXIT_BLOCKED
    except (ConfigError, LibraryError, AudioError, OperationError, ScheduleError, ValueError, OSError) as exc:
        out({"status": "error", "error": str(exc)}) if args.json else print(f"Error: {exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
