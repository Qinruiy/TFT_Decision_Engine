"""Pure in-memory single-match structured memory for TDE-TW.

This module is intentionally dependency-free and never writes to disk. It only keeps
structured, bounded match context (round snapshots, owned augments, core/abandoned comps)
and exposes a generation/match_id token so late async responses from an older match can
be rejected.
"""

from __future__ import annotations

from collections.abc import Mapping
import re
import threading
import time


_MAX_TEXT = 80
_MAX_STAGE = 16
_MAX_MATCH_ID = 48
_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,80}")
_STAGE_RE = re.compile(r"[1-9]-[1-9]")
_TREND_RE = re.compile(r"(?:flat|(?:hp|gold|lvl)[+-][0-9]{1,4}(?:,(?:hp|gold|lvl)[+-][0-9]{1,4}){0,2})")
ABANDON_REASONS = frozenset({
    "切换核心阵容", "切换锁阵目标", "解除锁阵", "玩家排除同行", "原因未知",
})


def _clean_text(value, limit=_MAX_TEXT):
    """Return bounded text for string values only; unexpected objects are never coerced."""
    if type(value) is not str:
        return None
    text = " ".join(value.split())
    if not text:
        return None
    return text if len(text) <= limit else text[: max(0, limit - 1)] + "…"


def _clean_id(value, limit=_MAX_TEXT):
    if type(value) is not str:
        return None
    text = value.strip()
    if not text or len(text) > limit or not _ID_RE.fullmatch(text):
        return None
    return text


def _clean_stage(value):
    if type(value) is not str:
        return None
    text = value.strip()
    return text if _STAGE_RE.fullmatch(text) else None


def _clean_reason(value):
    if type(value) is not str:
        return "原因未知"
    text = value.strip()
    return text if text in ABANDON_REASONS else "原因未知"


def _clean_trend(value):
    if type(value) is not str:
        return None
    text = value.strip()
    return text if len(text) <= 48 and _TREND_RE.fullmatch(text) else None


def _clean_int(value, low=None, high=None):
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if low is not None and value < low:
        return None
    if high is not None and value > high:
        return None
    return value


def _clip(text, limit):
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit == 1:
        return text[:1]
    return text[: limit - 1] + "…"


class MatchMemory:
    """Thread-safe, bounded, in-memory structured memory for one match at a time.

    Lifecycle: call :meth:`begin_match` (or :meth:`reset`) at match start/end. Every reset
    increments ``generation`` and creates a fresh ``match_id``; callers that start async
    work should capture ``token()`` and verify :meth:`is_current` before applying results.
    """

    def __init__(self, *, max_snapshots=64, max_augments=8, max_abandoned=12):
        self._lock = threading.RLock()
        self._max_snapshots = max(1, int(max_snapshots))
        self._max_augments = max(1, int(max_augments))
        self._max_abandoned = max(1, int(max_abandoned))
        self.generation = 0
        self.revision = 0
        self.match_id = None
        self._seq = 0
        self._snapshots = []
        self._augments = []
        self._core_comp = None
        self._abandoned = []

    # ------------------------------------------------------------------ lifecycle
    def begin_match(self, match_id=None, *, now=None):
        """Start a fresh match/epoch, clearing all prior match context and beginning a new budget epoch."""
        with self._lock:
            self.generation += 1
            self.revision += 1
            clean_id = _clean_id(match_id, _MAX_MATCH_ID)
            self.match_id = clean_id or f"tde-match-{self.generation}"
            self._seq = 0
            self._snapshots.clear()
            self._augments.clear()
            self._core_comp = None
            self._abandoned.clear()
            return self.generation, self.match_id

    def invalidate(self):
        """Invalidate in-flight async tokens while preserving same-match context and Jev budget."""
        with self._lock:
            self.generation += 1
            self.revision += 1
            return self.generation, self.match_id

    def reset(self, *, now=None):
        """Reset for a new match (alias of :meth:`begin_match`, increments generation)."""
        return self.begin_match(now=now)

    def end_match(self, *, now=None):
        """Reset at match end; increments generation and clears match context."""
        return self.begin_match(now=now)

    def token(self):
        """Return the current ``(generation, match_id)`` token."""
        with self._lock:
            return self.generation, self.match_id

    def version(self):
        """Return ``(generation, revision)`` used to reject stale async decisions."""
        with self._lock:
            return self.generation, self.revision

    def is_current(self, generation=None, match_id=None):
        """Return True only when the supplied generation/match_id still matches this match.

        At least one of ``generation`` or ``match_id`` must be provided. Passing both is
        recommended for async callbacks; either one mismatching returns False.
        """
        if generation is None and match_id is None:
            raise ValueError("generation or match_id is required")
        with self._lock:
            if generation is not None:
                if type(generation) is not int or generation != self.generation:
                    return False
            if match_id is not None:
                if type(match_id) is not str or self.match_id is None or match_id != self.match_id:
                    return False
            return True

    def token_is_current(self, token):
        """Validate a ``(generation, match_id)`` token returned by :meth:`token`."""
        if not isinstance(token, (tuple, list)) or len(token) != 2:
            return False
        return self.is_current(generation=token[0], match_id=token[1])

    # ------------------------------------------------------------------ snapshots
    def record_snapshot(self, stage=None, *, hp=None, gold=None, level=None, streak=None,
                        trend=None, now=None):
        """Record a bounded stage/round snapshot; consecutive duplicates are ignored."""
        if isinstance(stage, Mapping):
            data = stage
            stage = data.get("stage")
            hp = data.get("hp") if hp is None else hp
            gold = data.get("gold") if gold is None else gold
            level = data.get("level") if level is None else level
            streak = data.get("streak") if streak is None else streak
            trend = data.get("trend") if trend is None else trend
        stage_s = _clean_stage(stage)
        hp_i = _clean_int(hp, 0, 9999)
        gold_i = _clean_int(gold, 0, 9999)
        level_i = _clean_int(level, 0, 99)
        streak_i = _clean_int(streak, -20, 20)
        if not stage_s and hp_i is None and gold_i is None and level_i is None and streak_i is None:
            return False
        trend_s = _clean_trend(trend)
        with self._lock:
            last = self._snapshots[-1] if self._snapshots else None
            if last is not None and (last["stage"], last["hp"], last["gold"], last["level"], last["streak"]) == (
                    stage_s or "?", hp_i, gold_i, level_i, streak_i):
                return False
            if trend_s is None and last is not None:
                changes = []
                for label, key in (("hp", "hp"), ("gold", "gold"), ("lvl", "level")):
                    old, new = last.get(key), {"hp": hp_i, "gold": gold_i, "level": level_i}[key]
                    if old is not None and new is not None and old != new:
                        changes.append(f"{label}{new - old:+d}")
                trend_s = ",".join(changes) if changes else "flat"
            if trend_s is None:
                trend_s = "flat"
            self._seq += 1
            self.revision += 1
            entry = {
                "seq": self._seq,
                "stage": stage_s or "?",
                "hp": hp_i,
                "gold": gold_i,
                "level": level_i,
                "streak": streak_i,
                "trend": trend_s,
                "ts": round(float(now if now is not None else time.monotonic()), 3),
            }
            self._snapshots.append(entry)
            if len(self._snapshots) > self._max_snapshots:
                del self._snapshots[:-self._max_snapshots]
            return True

    # ------------------------------------------------------------------ augments
    def record_augment(self, augment_id, *, name=None, stage=None):
        """Record an owned augment, deduplicated by id."""
        aid = _clean_id(augment_id, _MAX_TEXT)
        if not aid:
            return False
        label = _clean_text(name, _MAX_TEXT)
        stage_s = _clean_stage(stage)
        with self._lock:
            for row in self._augments:
                if row["id"] == aid:
                    changed = False
                    if label and not row.get("name"):
                        row["name"] = label
                        changed = True
                    if stage_s and not row.get("stage"):
                        row["stage"] = stage_s
                        changed = True
                    if changed:
                        self.revision += 1
                    return False
            self._augments.append({"id": aid, "name": label, "stage": stage_s})
            self.revision += 1
            if len(self._augments) > self._max_augments:
                del self._augments[:-self._max_augments]
            return True

    def remove_augment(self, augment_id):
        aid = _clean_id(augment_id, _MAX_TEXT)
        if not aid:
            return False
        with self._lock:
            before = len(self._augments)
            self._augments = [row for row in self._augments if row["id"] != aid]
            changed = len(self._augments) != before
            if changed:
                self.revision += 1
            return changed

    def sync_augments(self, augment_ids, names=None):
        """Reconcile owned augments with the current list (dedupe, preserve order/labels)."""
        order, seen = [], set()
        if isinstance(augment_ids, (list, tuple, set)):
            for raw in augment_ids:
                aid = _clean_id(raw, _MAX_TEXT)
                if aid and aid not in seen:
                    seen.add(aid)
                    order.append(aid)
        order = order[-self._max_augments:]
        label_map = names if isinstance(names, Mapping) else {}
        with self._lock:
            existing = {row["id"]: dict(row) for row in self._augments}
            rebuilt = []
            for aid in order:
                old = existing.get(aid) or {}
                label = _clean_text(label_map.get(aid), _MAX_TEXT) or old.get("name")
                rebuilt.append({"id": aid, "name": label, "stage": old.get("stage")})
            changed = rebuilt != self._augments
            self._augments = rebuilt
            if changed:
                self.revision += 1
            return changed

    # ------------------------------------------------------------------ comps
    def set_core_comp(self, comp_id, *, name=None, stage=None, abandon_reason="切换核心阵容"):
        """Set the core comp intent, moving a replaced core comp to abandoned with a reason."""
        cid = _clean_id(comp_id, _MAX_TEXT)
        if not cid:
            return False
        label = _clean_text(name, _MAX_TEXT)
        stage_s = _clean_stage(stage)
        with self._lock:
            if self._core_comp and self._core_comp["id"] == cid:
                changed = False
                if label and self._core_comp.get("name") != label:
                    self._core_comp["name"] = label
                    changed = True
                if stage_s and self._core_comp.get("stage") != stage_s:
                    self._core_comp["stage"] = stage_s
                    changed = True
                if changed:
                    self.revision += 1
                return False
            previous = self._core_comp
            if previous:
                self._abandon_locked(previous["id"], abandon_reason, name=previous.get("name"),
                                     stage=previous.get("stage") or stage_s)
            self._abandoned = [row for row in self._abandoned if row["comp"] != cid]
            self._core_comp = {"id": cid, "name": label, "stage": stage_s}
            self.revision += 1
            return True

    def clear_core_comp(self, *, reason=None, stage=None):
        """Clear core comp intent; when reason is given, the previous comp is recorded abandoned."""
        with self._lock:
            previous = self._core_comp
            if not previous:
                return False
            if reason:
                self._abandon_locked(previous["id"], reason, name=previous.get("name"),
                                     stage=stage or previous.get("stage"))
            self._core_comp = None
            self.revision += 1
            return True

    def _abandon_locked(self, comp_id, reason, *, name=None, stage=None):
        cid = _clean_id(comp_id, _MAX_TEXT)
        if not cid:
            return False
        reason_s = _clean_reason(reason)
        label = _clean_text(name, _MAX_TEXT)
        stage_s = _clean_stage(stage)
        for row in self._abandoned:
            if row["comp"] == cid:
                changed = False
                if row.get("reason") != reason_s:
                    row["reason"] = reason_s
                    changed = True
                if label and not row.get("name"):
                    row["name"] = label
                    changed = True
                if stage_s and row.get("stage") != stage_s:
                    row["stage"] = stage_s
                    changed = True
                if changed:
                    self.revision += 1
                return False
        self._abandoned.append({"comp": cid, "name": label, "reason": reason_s,
                                "stage": stage_s})
        self.revision += 1
        if len(self._abandoned) > self._max_abandoned:
            del self._abandoned[:-self._max_abandoned]
        return True

    def abandon_comp(self, comp_id, reason="原因未知", *, name=None, stage=None):
        """Record an abandoned candidate comp, deduplicated by comp id while keeping its reason."""
        with self._lock:
            return self._abandon_locked(comp_id, reason, name=name, stage=stage)

    def reinstate_comp(self, comp_id):
        """Remove a comp from abandoned candidates (e.g. player un-excluded it)."""
        cid = _clean_id(comp_id, _MAX_TEXT)
        if not cid:
            return False
        with self._lock:
            before = len(self._abandoned)
            self._abandoned = [row for row in self._abandoned if row["comp"] != cid]
            changed = len(self._abandoned) != before
            if changed:
                self.revision += 1
            return changed

    # ------------------------------------------------------------------ export/summary
    def export(self):
        """Return a plain-dict snapshot of the current match memory."""
        with self._lock:
            return {
                "generation": self.generation,
                "revision": self.revision,
                "match_id": self.match_id,
                "core_comp": dict(self._core_comp) if self._core_comp else None,
                "augments": [dict(row) for row in self._augments],
                "abandoned_comps": [dict(row) for row in self._abandoned],
                "snapshots": [dict(row) for row in self._snapshots],
            }

    def snapshot(self):
        """Alias of :meth:`export` for callers that prefer snapshot terminology."""
        return self.export()

    @staticmethod
    def _label(row):
        return row.get("name") or row.get("id") or row.get("comp") or "?"

    def summary(self, max_chars=600):
        """Return a compact, bounded, deduplicated text summary for prompts/logs."""
        limit = max(0, int(max_chars))
        if limit == 0:
            return ""
        with self._lock:
            parts = []
            if self.generation or self._snapshots or self._augments or self._core_comp:
                parts.append(f"g{self.generation}")
            if self._core_comp:
                parts.append("core=" + self._label(self._core_comp))
            if self._augments:
                labels = []
                for row in self._augments[-4:]:
                    label = self._label(row)
                    if label not in labels:
                        labels.append(label)
                parts.append("aug=" + ",".join(labels))
            if self._abandoned:
                rows = []
                for row in self._abandoned[-3:]:
                    label = f"{self._label(row)}({row.get('reason') or '原因未知'})"
                    if label not in rows:
                        rows.append(label)
                parts.append("abandoned=" + ";".join(rows))
            if self._snapshots:
                rows = []
                seen = set()
                for snap in self._snapshots[-4:]:
                    bits = [snap.get("stage") or "?"]
                    if snap.get("hp") is not None:
                        bits.append(f"hp{snap['hp']}")
                    if snap.get("gold") is not None:
                        bits.append(f"g{snap['gold']}")
                    if snap.get("level") is not None:
                        bits.append(f"lv{snap['level']}")
                    if snap.get("streak") is not None:
                        bits.append(f"s{snap['streak']:+d}")
                    if snap.get("trend"):
                        bits.append(str(snap["trend"]))
                    row = "/".join(bits)
                    if row not in seen:
                        seen.add(row)
                        rows.append(row)
                parts.append("recent=" + ";".join(rows))
            return _clip(" | ".join(parts), limit)

    def jev_summary(self, max_chars=480):
        """Return the structured allowlisted summary intended for the Jev request payload.

        Only trusted IDs / strict enums / strict numeric or formatted fields are emitted;
        user-facing display names are never included in outbound summaries.
        """
        limit = max(0, int(max_chars))
        if limit == 0:
            return {}
        with self._lock:
            result = {"generation": self.generation}
            core_id = _clean_id(self._core_comp.get("id"), _MAX_TEXT) if self._core_comp else None
            if core_id and not core_id.startswith("custom:"):
                result["core_comp"] = core_id
            augments = []
            for row in self._augments:
                aid = _clean_id(row.get("id"), _MAX_TEXT)
                if aid and not aid.startswith("custom:") and aid not in augments:
                    augments.append(aid)
            if augments:
                result["augments"] = augments[-4:]
            abandoned = []
            for row in self._abandoned[-3:]:
                comp = _clean_id(row.get("comp"), _MAX_TEXT)
                if comp and comp.startswith("custom:"):
                    comp = None
                reason = _clean_reason(row.get("reason"))
                if comp:
                    entry = {"comp": comp, "reason": reason}
                    if entry not in abandoned:
                        abandoned.append(entry)
            if abandoned:
                result["abandoned_comps"] = abandoned
            recent = []
            for snap in self._snapshots[-4:]:
                stage = _clean_stage(snap.get("stage"))
                if not stage:
                    continue
                row = {"stage": stage}
                for key in ("hp", "gold", "level", "streak"):
                    num = _clean_int(snap.get(key), {"hp": 0, "gold": 0, "level": 0, "streak": -20}[key],
                                     {"hp": 9999, "gold": 9999, "level": 99, "streak": 20}[key])
                    if num is not None:
                        row[key] = num
                trend = _clean_trend(snap.get("trend"))
                if trend:
                    row["trend"] = trend
                if row not in recent:
                    recent.append(row)
            if recent:
                result["recent"] = recent
            return result
