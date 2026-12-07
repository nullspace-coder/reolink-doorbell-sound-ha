"""Seasonal / time-based sound rules.

The scheduler only acts on transitions: when the sound a rule calls for changes (a rule starts or
ends, or a daily rotation moves on), it applies the new one through the normal verified flow. It
never fights a manual change in between.

schedule:
  enabled: true
  interval: 300            # seconds between evaluations
  default: null            # when no rule matches: null (leave alone), "builtin", or a sound name
  rules:
    - name: Halloween
      dates: "10-15..11-01"        # MM-DD..MM-DD, may wrap the year end
      sound: "Spooky laugh"        # a library sound, or "builtin"
      priority: 10
    - name: Christmas
      dates: "12-01..12-26"
      tag: christmas               # rotate through every sound tagged "christmas"
      pick: daily                  # daily | random | sequential
    - name: Quiet evenings
      weekdays: [mon, tue, wed, thu, fri]
      time: "21:00..07:00"         # may wrap midnight
      sound: "Soft chime"
      doorbells: [front]           # default: all doorbells
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import random
from datetime import date, datetime, time
from typing import Any

from .library import LibraryError
from .operations import BUILTIN, Busy, Manager

_LOG = logging.getLogger(__name__)
WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
PICKS = ("daily", "random", "sequential")


class ScheduleError(ValueError):
    pass


def _mmdd(text: str) -> tuple[int, int]:
    try:
        m, d = (int(x) for x in text.strip().split("-"))
        date(2024, m, d)  # leap year accepts 02-29
        return m, d
    except (ValueError, TypeError):
        raise ScheduleError(f"Invalid date '{text}', use MM-DD") from None


def _hhmm(text: str) -> time:
    try:
        return time.fromisoformat(text.strip())
    except ValueError:
        raise ScheduleError(f"Invalid time '{text}', use HH:MM") from None


def _range(text: str, parse):
    parts = str(text).split("..")
    if len(parts) != 2:
        raise ScheduleError(f"Invalid range '{text}', use START..END")
    return parse(parts[0]), parse(parts[1])


def _within(value, start, end) -> bool:
    return start <= value <= end if start <= end else value >= start or value <= end


def validate_rules(schedule: dict, doorbells: list[str]) -> list[dict]:
    rules = schedule.get("rules") or []
    if not isinstance(rules, list):
        raise ScheduleError("schedule.rules must be a list")
    names = set()
    for i, r in enumerate(rules):
        if not isinstance(r, dict):
            raise ScheduleError(f"Rule {i + 1} must be a mapping")
        name = r.get("name") or f"rule-{i + 1}"
        if name in names:
            raise ScheduleError(f"Duplicate rule name '{name}'")
        names.add(name)
        if bool(r.get("sound")) == bool(r.get("tag")):
            raise ScheduleError(f"Rule '{name}' needs exactly one of sound or tag")
        if r.get("dates"):
            _range(r["dates"], _mmdd)
        if r.get("time"):
            _range(r["time"], _hhmm)
        for wd in r.get("weekdays") or []:
            if str(wd).lower()[:3] not in WEEKDAYS:
                raise ScheduleError(f"Rule '{name}': unknown weekday '{wd}'")
        if r.get("pick", "daily") not in PICKS:
            raise ScheduleError(f"Rule '{name}': pick must be one of {', '.join(PICKS)}")
        for db in r.get("doorbells") or []:
            if db not in doorbells:
                raise ScheduleError(f"Rule '{name}': unknown doorbell '{db}'")
    return rules


def rule_active(rule: dict, now: datetime) -> bool:
    if rule.get("enabled", True) is False:
        return False
    if rule.get("dates"):
        start, end = _range(rule["dates"], _mmdd)
        if not _within((now.month, now.day), start, end):
            return False
    if rule.get("weekdays"):
        if WEEKDAYS[now.weekday()] not in [str(w).lower()[:3] for w in rule["weekdays"]]:
            return False
    if rule.get("time"):
        start, end = _range(rule["time"], _hhmm)
        if not _within(now.time().replace(second=0, microsecond=0), start, end):
            return False
    return True


class Scheduler:
    def __init__(self, manager: Manager):
        self.m = manager
        self._task: asyncio.Task | None = None
        self.last_run: str | None = None
        self.last_results: dict[str, Any] = {}

    @property
    def schedule(self) -> dict:
        return self.m.config.schedule or {}

    @property
    def enabled(self) -> bool:
        return bool(self.schedule.get("enabled", True)) and bool(self.schedule.get("rules") or self.schedule.get("default"))

    def set_enabled(self, value: bool) -> None:
        self.m.config.schedule = dict(self.schedule) | {"enabled": bool(value)}
        if self.m.config.path:
            self.m.config.save()

    def replace(self, schedule: dict) -> None:
        validate_rules(schedule, list(self.m.config.doorbells))
        self.m.config.schedule = schedule
        if self.m.config.path:
            self.m.config.save()

    def desired(self, doorbell: str, now: datetime | None = None) -> dict | None:
        """The target the schedule wants right now: {'key', 'rule', 'sound' or builtin} or None."""
        now = now or datetime.now().astimezone()
        rules = validate_rules(self.schedule, list(self.m.config.doorbells))
        candidates = [
            (r.get("priority", 0), -i, r) for i, r in enumerate(rules)
            if (not r.get("doorbells") or doorbell in r["doorbells"]) and rule_active(r, now)
        ]
        if candidates:
            rule = max(candidates, key=lambda c: (c[0], c[1]))[2]
            return self._resolve(doorbell, rule.get("name") or "rule", rule, now)
        default = self.schedule.get("default")
        if default:
            return self._resolve(doorbell, "default", {"sound": default}, now)
        return None

    def _resolve(self, doorbell: str, rule_name: str, rule: dict, now: datetime) -> dict:
        if rule.get("sound"):
            if str(rule["sound"]).lower() in (BUILTIN, "built-in", "default"):
                return {"key": f"{rule_name}:{BUILTIN}", "rule": rule_name, "builtin": True, "name": "Built-in chime"}
            meta = self.m.library.get(rule["sound"])
            return {"key": f"{rule_name}:{meta['id']}", "rule": rule_name, "sound_id": meta["id"], "name": meta["name"]}
        pool = sorted(self.m.library.by_tag(rule["tag"]), key=lambda m: m["name"].lower())
        if not pool:
            raise LibraryError(f"No sounds tagged '{rule['tag']}' for rule '{rule_name}'")
        pick = rule.get("pick", "daily")
        st = self.m.state(doorbell)
        sched_state = st.state.get("scheduler", {})
        if pick == "daily":
            seed = int(hashlib.sha256(f"{rule_name}:{now.date().isoformat()}".encode()).hexdigest(), 16)
            choice = pool[seed % len(pool)] if len(pool) > 1 else pool[0]
            # Avoid repeating yesterday's sound when there is a choice.
            prev = sched_state.get("current", {})
            if len(pool) > 1 and prev.get("rule") == rule_name and prev.get("sound_id") == choice["id"] \
                    and prev.get("day") != now.date().isoformat():
                choice = pool[(pool.index(choice) + 1) % len(pool)]
            key = f"{rule_name}:{rule['tag']}:{now.date().isoformat()}"
        else:
            active_rule = sched_state.get("current", {}).get("rule")
            if active_rule == rule_name and sched_state.get("current", {}).get("sound_id") in [m["id"] for m in pool]:
                # Keep the current pick for as long as the rule stays active.
                choice = next(m for m in pool if m["id"] == sched_state["current"]["sound_id"])
                key = sched_state["current"]["key"]
            else:
                if pick == "random":
                    choice = random.choice(pool)
                else:
                    counter = sched_state.get("counters", {}).get(rule_name, -1) + 1
                    choice = pool[counter % len(pool)]
                key = f"{rule_name}:{rule['tag']}:{now.isoformat()}"
        return {"key": key, "rule": rule_name, "sound_id": choice["id"], "name": choice["name"],
                "day": now.date().isoformat()}

    async def tick(self, now: datetime | None = None, dry_run: bool = False) -> dict:
        results = {}
        if not self.enabled:
            return {"enabled": False}
        for name in self.m.config.doorbells:
            st = self.m.state(name)
            sched_state = st.state.get("scheduler", {})
            try:
                target = self.desired(name, now)
            except (LibraryError, ValueError) as exc:
                results[name] = {"status": "error", "error": str(exc)}
                continue
            current_key = sched_state.get("current", {}).get("key")
            if target is None:
                if current_key is not None:
                    st.update_state(scheduler=sched_state | {"current": {}})
                results[name] = {"status": "idle"}
                continue
            if target["key"] == current_key:
                results[name] = {"status": "unchanged", "target": target}
                continue
            if dry_run:
                results[name] = {"status": "would-apply", "target": target}
                continue
            try:
                if target.get("builtin"):
                    result = await self.m.builtin(name, reason=f"schedule: {target['rule']}")
                else:
                    result = await self.m.send(name, target["sound_id"], reason=f"schedule: {target['rule']}")
            except Busy as exc:
                results[name] = {"status": "busy", "error": str(exc)}
                continue
            except Exception as exc:  # keep running; retried next tick
                _LOG.warning("Schedule apply failed for %s: %s", name, exc)
                results[name] = {"status": "error", "error": str(exc), "target": target}
                st.update_state(scheduler=sched_state | {"last_error": str(exc)})
                continue
            counters = dict(sched_state.get("counters", {}))
            counters[target["rule"]] = counters.get(target["rule"], -1) + 1
            st.update_state(scheduler={"current": target, "counters": counters, "last_error": None})
            results[name] = {"status": "applied", "target": target, "backup": result.get("backup")}
        self.last_run = datetime.now().astimezone().isoformat(timespec="seconds")
        self.last_results = results
        return results

    async def run_forever(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:  # pragma: no cover
                _LOG.exception("Scheduler tick failed")
            await asyncio.sleep(max(30, int(self.schedule.get("interval", 300))))

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self.run_forever(), name="doorbell-scheduler")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with __import__("contextlib").suppress(asyncio.CancelledError):
                await self._task
            self._task = None
