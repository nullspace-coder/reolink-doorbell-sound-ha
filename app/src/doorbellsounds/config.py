"""YAML configuration: doorbells, credentials, data paths, web, MQTT, schedule and TTS."""

from __future__ import annotations

import getpass
import logging
import os
import re
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .tts import TTSSettings

_LOG = logging.getLogger(__name__)
NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")


def default_config_path() -> Path:
    env = os.environ.get("DOORBELL_SOUNDS_CONFIG")
    if env:
        return Path(env)
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "doorbell-sounds" / "config.yaml"


def default_data_dir() -> Path:
    base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return base / "doorbell-sounds"


class ConfigError(ValueError):
    pass


@dataclass
class DoorbellConfig:
    name: str
    host: str
    username: str = "admin"
    port: int = 9000
    password: str | None = None
    password_file: str | None = None
    password_env: str | None = None
    label: str | None = None

    def resolve_password(self, interactive: bool = True) -> str:
        if self.password:
            return self.password
        if self.password_env and os.environ.get(self.password_env):
            return os.environ[self.password_env]
        if self.password_file:
            return Path(self.password_file).expanduser().read_text().strip()
        if interactive and sys.stdin.isatty():
            return getpass.getpass(f"Password for {self.username}@{self.name} ({self.host}): ")
        raise ConfigError(f"No password for doorbell '{self.name}'. Set password, password_file or password_env.")

    def public(self) -> dict:
        return {"name": self.name, "label": self.label or self.name, "host": self.host, "port": self.port,
                "username": self.username}


@dataclass
class WebConfig:
    host: str = "127.0.0.1"
    port: int = 8099
    token: str | None = None
    trusted_proxies: list[str] = field(default_factory=list)  # e.g. ["172.30.32.2"] for HA ingress


@dataclass
class MQTTConfig:
    enabled: bool = False
    host: str = "localhost"
    port: int = 1883
    username: str | None = None
    password: str | None = None
    tls: bool = False
    base_topic: str = "doorbell_sounds"
    discovery_prefix: str = "homeassistant"


@dataclass
class Config:
    path: Path | None = None
    data_dir: Path = field(default_factory=default_data_dir)
    ffmpeg: str | None = None
    allowlist_extra: Path | None = None
    allow_untested_reolink_aio: bool = False
    allow_public_address: bool = False
    keep_sources: bool = True
    backups_keep: int = 30
    history_keep: int = 50
    readback_timeout: float = 20
    doorbells: dict[str, DoorbellConfig] = field(default_factory=dict)
    web: WebConfig = field(default_factory=WebConfig)
    mqtt: MQTTConfig = field(default_factory=MQTTConfig)
    schedule: dict = field(default_factory=dict)
    tts: TTSSettings = field(default_factory=TTSSettings)
    raw: dict = field(default_factory=dict)

    def doorbell(self, name: str | None) -> DoorbellConfig:
        if not self.doorbells:
            raise ConfigError("No doorbells configured. Add one with: doorbell-sounds doorbell add NAME --host IP")
        if name is None:
            if len(self.doorbells) == 1:
                return next(iter(self.doorbells.values()))
            raise ConfigError(f"Several doorbells configured; choose one with -d ({', '.join(self.doorbells)})")
        try:
            return self.doorbells[name]
        except KeyError:
            raise ConfigError(f"Unknown doorbell '{name}' ({', '.join(self.doorbells) or 'none configured'})") from None

    # -------------------------------------------------------- persistence

    def save(self) -> None:
        if self.path is None:
            raise ConfigError("No config path")
        data = dict(self.raw)
        data["doorbells"] = {
            n: {k: v for k, v in vars(d).items() if k != "name" and v is not None} for n, d in self.doorbells.items()
        }
        data["schedule"] = self.schedule
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            yaml.safe_dump(data, fh, sort_keys=False)
        os.replace(tmp, self.path)


def _section(cls, data: dict | None):
    data = data or {}
    unknown = set(data) - set(cls.__dataclass_fields__)
    if unknown:
        raise ConfigError(f"Unknown {cls.__name__} keys: {', '.join(sorted(unknown))}")
    return cls(**data)


def load(path: Path | None = None) -> Config:
    path = Path(path) if path else default_config_path()
    raw: dict = {}
    if path.exists():
        mode = path.stat().st_mode
        if mode & (stat.S_IRGRP | stat.S_IROTH):
            _LOG.warning("%s is readable by other users; it may contain doorbell passwords (chmod 600 it)", path)
        raw = yaml.safe_load(path.read_text()) or {}
        if not isinstance(raw, dict):
            raise ConfigError(f"{path} must contain a mapping")
    cfg = Config(path=path, raw=raw)
    for key in ("ffmpeg", "allow_untested_reolink_aio", "allow_public_address", "keep_sources", "backups_keep",
                "history_keep", "readback_timeout"):
        if key in raw:
            setattr(cfg, key, raw[key])
    if raw.get("data_dir"):
        cfg.data_dir = Path(raw["data_dir"]).expanduser()
    if os.environ.get("DOORBELL_SOUNDS_DATA"):
        cfg.data_dir = Path(os.environ["DOORBELL_SOUNDS_DATA"])
    if raw.get("allowlist_extra"):
        cfg.allowlist_extra = Path(raw["allowlist_extra"]).expanduser()
    for name, entry in (raw.get("doorbells") or {}).items():
        if not NAME_RE.fullmatch(str(name)):
            raise ConfigError(f"Doorbell name '{name}' must be lowercase letters, digits, - or _")
        if not isinstance(entry, dict) or "host" not in entry:
            raise ConfigError(f"Doorbell '{name}' needs a host")
        cfg.doorbells[name] = _section(DoorbellConfig, {"name": name, **entry})
    cfg.web = _section(WebConfig, raw.get("web"))
    cfg.mqtt = _section(MQTTConfig, raw.get("mqtt"))
    cfg.tts = _section(TTSSettings, raw.get("tts"))
    cfg.schedule = raw.get("schedule") or {}
    return cfg
