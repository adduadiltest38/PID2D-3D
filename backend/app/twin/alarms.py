"""Alarm handling in the ISA-18.2 style: limits, deadband, acknowledge, return to normal, first-out.

Analog limits are % of the tag's range (HH 90, H 80, L 20, LL 10) with a 1 % deadband: an alarm
comes in past its limit and clears only once the value is back inside by the deadband. Discrete
alarms (switch trips, relief valve lift, bad signal) are set on / off by the engine.

Status: normal -> active_unack -> (ack) active_ack -> (clears) normal
                active_unack -> (clears) rtn_unack -> (ack) normal
The first alarm to come in while no alarm is active starts an upset and is its first-out.
"""
from dataclasses import dataclass

from app.twin.schema import AlarmState

LIMITS_PCT = {"HH": 90.0, "H": 80.0, "L": 20.0, "LL": 10.0}
DEADBAND_PCT = 1.0
PRIORITY = {"HH": 1, "LL": 1, "TRIP": 1, "LIFT": 1, "H": 2, "L": 2, "BAD": 3}
TIMELINE_MAX = 2000
WORDS = {"HH": "high-high", "H": "high", "L": "low", "LL": "low-low"}


@dataclass
class _Alarm:
    id: str
    key: str
    condition: str
    message: str
    limit_pct: float | None = None  # analog only
    active: bool = False
    acked: bool = True
    since_s: float = 0.0

    @property
    def status(self) -> str:
        if self.active:
            return "active_ack" if self.acked else "active_unack"
        return "normal" if self.acked else "rtn_unack"


class AlarmManager:
    def __init__(self) -> None:
        self._alarms: dict[str, _Alarm] = {}
        self._analog: dict[str, list[_Alarm]] = {}  # key -> its limit alarms
        self.first_out: str | None = None
        self.timeline: list[tuple[float, str, str, str]] = []  # (t, alarm id, status, message)

    # definitions
    def define_analog(self, key: str, limits: list[str], tag_words: str) -> None:
        group = []
        for lim in limits:
            a = _Alarm(id=f"{key}.{lim}", key=key, condition=lim, limit_pct=LIMITS_PCT[lim],
                       message=f"{tag_words} {WORDS[lim]}")
            self._alarms[a.id] = a
            group.append(a)
        self._analog[key] = group

    def define(self, key: str, condition: str, message: str) -> str:
        a = _Alarm(id=f"{key}.{condition}", key=key, condition=condition, message=message)
        self._alarms[a.id] = a
        return a.id

    # updates
    def update_analog(self, key: str, pct: float | None, t: float) -> None:
        """pct = value as % of range; None (bad signal) holds the limit alarms as they are."""
        if pct is None:
            return
        for a in self._analog.get(key, ()):
            lim = a.limit_pct
            if a.condition in ("HH", "H"):
                on = pct > lim if not a.active else pct > lim - DEADBAND_PCT
            else:
                on = pct < lim if not a.active else pct < lim + DEADBAND_PCT
            self._set(a, on, t)

    def set(self, alarm_id: str, active: bool, t: float) -> None:
        self._set(self._alarms[alarm_id], active, t)

    def _set(self, a: _Alarm, active: bool, t: float) -> None:
        if active == a.active:
            return
        if active and not any(x.active for x in self._alarms.values()):
            self.first_out = a.id  # a new upset starts
        a.active, a.since_s = active, t
        if active:
            a.acked = False
        self._log(t, a)
        if not any(x.active for x in self._alarms.values()) and all(x.acked for x in self._alarms.values()):
            self.first_out = None

    def ack(self, alarm_id: str, t: float) -> bool:
        a = self._alarms.get(alarm_id)
        if a is None or a.acked:
            return False
        a.acked, a.since_s = True, t
        self._log(t, a)
        if not any(x.active or not x.acked for x in self._alarms.values()):
            self.first_out = None
        return True

    def ack_all(self, t: float) -> int:
        return sum(self.ack(i, t) for i in list(self._alarms))

    def _log(self, t: float, a: _Alarm) -> None:
        self.timeline.append((round(t, 2), a.id, a.status, a.message))
        if len(self.timeline) > TIMELINE_MAX:
            del self.timeline[: len(self.timeline) - TIMELINE_MAX]

    # views
    def states(self) -> list[AlarmState]:
        """Every alarm not in `normal`, highest priority then newest first."""
        out = [AlarmState(id=a.id, key=a.key, condition=a.condition, priority=PRIORITY[a.condition],
                          status=a.status, since_s=round(a.since_s, 2), message=a.message,
                          first_out=a.id == self.first_out)
               for a in self._alarms.values() if a.status != "normal"]
        return sorted(out, key=lambda s: (s.priority, -s.since_s, s.id))

    def is_active(self, alarm_id: str) -> bool:
        return self._alarms[alarm_id].active

    def ids(self) -> list[str]:
        return list(self._alarms)
