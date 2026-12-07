"""Home Assistant add-on entry point: build /data/config.yaml from the add-on options, then serve.

Doorbells, MQTT and web settings come from the add-on options and the Supervisor on every start;
the schedule (edited in the web UI) is kept from the previous config file.
"""

import json
import logging
import os
import sys
import urllib.request
from pathlib import Path

import yaml

DATA = Path(os.environ.get("ADDON_DATA", "/data"))
CONFIG = DATA / "config.yaml"
INGRESS_PROXY = "172.30.32.2"


def supervisor_mqtt() -> dict | None:
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return None
    req = urllib.request.Request("http://supervisor/services/mqtt", headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=10) as res:
            return json.load(res).get("data") or None
    except Exception as exc:  # MQTT add-on not installed or not ready
        logging.warning("No MQTT service from the Supervisor (%s); MQTT disabled", exc)
        return None


def build_config(options: dict, mqtt: dict | None, previous: dict | None) -> dict:
    previous = previous or {}
    doorbells = {}
    for d in options.get("doorbells", []):
        entry = {"host": d["host"], "username": d.get("username") or "admin", "password": d.get("password") or None}
        if d.get("port"):
            entry["port"] = d["port"]
        if d.get("label"):
            entry["label"] = d["label"]
        doorbells[d["name"]] = entry
    cfg = {
        "data_dir": str(DATA),
        "ffmpeg": "/usr/bin/ffmpeg",
        "backups_keep": options.get("backups_keep", 30),
        "doorbells": doorbells,
        "web": {"host": "0.0.0.0", "port": 8099, "trusted_proxies": [INGRESS_PROXY]},
        "schedule": previous.get("schedule") or {"enabled": True, "interval": 300, "default": None, "rules": []},
    }
    if previous.get("tts"):
        cfg["tts"] = previous["tts"]
    if mqtt and options.get("mqtt_discovery", True):
        cfg["mqtt"] = {"enabled": True, "host": mqtt.get("host", "core-mosquitto"), "port": mqtt.get("port", 1883),
                       "username": mqtt.get("username"), "password": mqtt.get("password"), "tls": bool(mqtt.get("ssl"))}
    return cfg


def main() -> None:
    options = json.loads((DATA / "options.json").read_text())
    logging.basicConfig(level=options.get("log_level", "info").upper(), format="%(levelname)s %(name)s: %(message)s")
    previous = yaml.safe_load(CONFIG.read_text()) if CONFIG.exists() else None
    cfg = build_config(options, supervisor_mqtt(), previous)
    fd = os.open(CONFIG, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        yaml.safe_dump(cfg, fh, sort_keys=False)
    os.environ["DOORBELL_SOUNDS_CONFIG"] = str(CONFIG)
    from doorbellsounds.cli import main as cli

    verbosity = {"warning": [], "info": ["-v"], "debug": ["-vv"]}[options.get("log_level", "info")]
    sys.exit(cli([*verbosity, "-c", str(CONFIG), "serve"]))


if __name__ == "__main__":
    main()
