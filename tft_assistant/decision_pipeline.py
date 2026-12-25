"""Lightweight pure-Python recognition -> decision -> render pipeline.

This module intentionally depends only on the Python standard library so the
decision policy can be unit-tested without Qt, OCR models, image libraries or
network stacks.  The Qt shell (``qt_ui/app.py``) remains responsible for the
actual screen capture, OCR worker threads and widget rendering, while this
module owns the explicit phase transitions and safety gates:

    PAUSED / UNCERTAIN -> CAPTURE -> OCR_SCAN -> SELF_VERIFY
        -> RULE_DECIDE -> JEV_TRIGGER -> RENDER

All helpers here are side-effect free unless they mutate a ``DecisionPipeline``
instance.  No code in this module reads game memory, injects input, captures
network traffic or performs any I/O.
"""
from collections import deque
from dataclasses import dataclass
from enum import Enum
import math

MAX_PHASE_HISTORY = 256


class Phase(str, Enum):
    """Explicit phases of the lightweight recognition-decision pipeline."""

    PAUSED = "PAUSED"
    UNCERTAIN = "UNCERTAIN"
    CAPTURE = "CAPTURE"
    OCR_SCAN = "OCR_SCAN"
    SELF_VERIFY = "SELF_VERIFY"
    RULE_DECIDE = "RULE_DECIDE"
    JEV_TRIGGER = "JEV_TRIGGER"
    RENDER = "RENDER"


@dataclass(frozen=True)
class SessionDecision:
    """Result of applying a session-log poll to the pipeline."""

    phase: Phase
    paused: bool
    uncertain: bool
    new_match: bool
    reset_budget: bool
    invalidate_jev: bool
    begin_memory: bool
    invalidate_memory: bool
    bump_generation: bool
    close_game_frames: bool
    reset_shop_retry: bool
    uncertain_in_match: bool
    clear_scan: bool
    reset_progress: bool
    save_active_state: bool
    set_lobby_gap: bool
    reset_auto_attempt: bool
    status: str = ""


@dataclass(frozen=True)
class FrameVerifyDecision:
    """Result of the self-verify guard for one incoming scan frame."""

    skip: bool
    reason: str = ""
    empty_streak: int = 0
    pending_scout_ts: float = 0.0
    saw_lobby_gap: bool = False
    record_empty: bool = False
    record_scout: bool = False


@dataclass(frozen=True)
class ShopVerifyDecision:
    """Result of verifying a shop OCR frame (single empty-shop bypass)."""

    retry_allowed: bool
    blank: bool
    previous_had_items: bool
    changed: bool
    retry_attempts: int = 0


@dataclass(frozen=True)
class JevTriggerDecision:
    """Gate result for the Jev turning-point trigger."""

    allowed: bool
    reason: str = ""


@dataclass(frozen=True)
class ShopScanPayload:
    """Validated shop-scan queue entry (all 5 slots and raw labels checked)."""

    shop_units: tuple
    shop_raw: tuple
    fingerprint: object
    layout: str
    elapsed: float
    generation: int
    error: object = None
    shop_upgrade_ready: tuple | None = None


@dataclass(frozen=True)
class RenderResult:
    """Structured pipeline output consumed by overlay refresh/tests."""

    phase: Phase
    rendered: bool
    should_show: bool
    jev_triggered: bool
    warning: str = ""
    payload_present: bool = False
    has_capture_warning: bool = False
    jev_gate_hit: bool = False
    jev_dispatched: bool = False


def parse_stage_tuple(stage):
    parts = str(stage or "").strip().split("-")
    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
        return int(parts[0]), int(parts[1])
    return None


def _base_item_id(identifier):
    """Local copy of the item-family normalizer (keeps this module stdlib-only)."""
    text = str(identifier or "")
    if text.endswith("_PrismaticQuestItem"):
        return text[:-len("_PrismaticQuestItem")] + "_Emblem"
    if text.endswith("PrismaticQuestItem"):
        return text[:-len("PrismaticQuestItem")] + "_Emblem"
    if text.endswith("_Radiant"):
        return text[:-len("_Radiant")]
    if text.endswith("Radiant"):
        return text[:-len("Radiant")]
    if "RadiantLuckyItemChest" in text:
        return text.replace("RadiantLuckyItemChest", "LuckyItemChest")
    return text


def is_empty_lobby_frame(scan):
    """Return True when a scan contains zero in-game HUD/board/shop/augment signals."""
    if not isinstance(scan, dict):
        return True
    return (
        scan.get("stage") is None
        and scan.get("level") is None
        and scan.get("gold") is None
        and not any(scan.get("shop_units") or ())
        and not (scan.get("traits") or ())
        and not (scan.get("equipped_items") or ())
        and not (scan.get("inventory_items") or ())
        and not (scan.get("recap_units") or ())
        and not (scan.get("augment_choices") or ())
    )


def is_suspected_scout_frame(prev_scan, new_scan):
    """Detect a sudden single-frame disjoint board caused by scouting an opponent's arena."""
    if not isinstance(prev_scan, dict) or not isinstance(new_scan, dict):
        return False
    if new_scan.get("augment_choices"):
        return False
    prev_stage = prev_scan.get("stage")
    new_stage = new_scan.get("stage")
    if not prev_stage or not new_stage or prev_stage != new_stage:
        return False
    prev_traits = {
        t.get("id") for t in (prev_scan.get("traits") or ())
        if isinstance(t, dict) and t.get("id") and t.get("active")
    }
    new_traits = {
        t.get("id") for t in (new_scan.get("traits") or ())
        if isinstance(t, dict) and t.get("id") and t.get("active")
    }
    if len(prev_traits) >= 2 and len(new_traits) >= 2 and not (prev_traits & new_traits):
        return True
    prev_eq = {
        _base_item_id(x) for x in (prev_scan.get("equipped_items") or ())
        if x and "Component_" not in str(x)
    }
    new_eq = {
        _base_item_id(x) for x in (new_scan.get("equipped_items") or ())
        if x and "Component_" not in str(x)
    }
    if len(prev_eq) >= 2 and len(new_eq) >= 2 and not (prev_eq & new_eq):
        return True
    return False


def is_new_match_transition(prev_scan, new_scan):
    """Return True when a live scan clearly indicates the player entered a new TFT match."""
    if not prev_scan or not new_scan:
        return False
    prev_st = parse_stage_tuple(prev_scan.get("stage"))
    new_st = parse_stage_tuple(new_scan.get("stage"))
    prev_lv = prev_scan.get("level")
    new_lv = new_scan.get("level")
    # Returning to Stage 1-x after reaching Stage 2-1+ or Level 5+ is unambiguously a new match.
    if new_st is not None and new_st[0] == 1:
        if (prev_st is not None and prev_st >= (2, 1)) or (isinstance(prev_lv, int) and prev_lv >= 5):
            return True
    # Jumping from Stage 3-1+ / Level 6+ directly to Stage 2-1 / 2-2 at low level (<=4) also means a new match.
    if new_st in ((2, 1), (2, 2)) and isinstance(new_lv, int) and new_lv <= 4:
        if (prev_st is not None and prev_st >= (3, 1)) or (isinstance(prev_lv, int) and prev_lv >= 6):
            return True
    # Dropping from Stage 2-2+ / Level 5+ to Level 1-3 without stage OCR is a new match only when
    # the frame has no mid/late board signals (prevents carousel/VFX false resets at Stage 5+).
    if new_st is None and isinstance(new_lv, int) and 1 <= new_lv <= 3:
        if (prev_st is not None and prev_st >= (2, 2)) or (isinstance(prev_lv, int) and prev_lv >= 5):
            has_completed_eq = any(
                x and "Component_" not in str(x)
                for x in (new_scan.get("equipped_items") or ())
            )
            active_traits = sum(
                1 for t in (new_scan.get("traits") or ())
                if isinstance(t, dict) and t.get("active")
            )
            new_gold = new_scan.get("gold")
            if not has_completed_eq and active_traits <= 1 and not (isinstance(new_gold, int) and new_gold >= 15):
                return True
    return False


def jev_runtime_enabled(jev, env_value):
    """Single runtime gate for Jev memory sync and outbound advice."""
    return (jev is not None
            and not getattr(jev, "blocked", False)
            and env_value == "1")


def capture_failure_unresolved(entry):
    widget = entry.get("widget") if isinstance(entry, dict) else entry
    return getattr(widget, "excluded_from_capture", False) is not True


def capture_failure_hidden(entry, widget_visible):
    if not isinstance(entry, dict):
        return True
    if not entry.get("hidden", True) or entry.get("hide_error"):
        return False
    widget = entry.get("widget")
    return not widget_visible(widget) if widget is not None else True


def summarize_capture_protection_failures(failures, *, is_hidden):
    """Build one warning from per-window hide/protection state; emergency warnings win."""
    labels = list(failures)
    if not labels:
        return ""
    emergency = [label for label in labels if not is_hidden(failures[label])]
    if emergency:
        details = []
        for label in emergency:
            entry = failures[label]
            error = entry.get("hide_error") or "窗口隐藏后仍可见（isVisible=True）"
            details.append(f"{label}（{error}）")
        hidden_ok = [label for label in labels if label not in emergency]
        warning = ("警告：防截屏保护恢复失败（" + "、".join(labels)
                   + "），且隐藏未受保护窗口失败（" + "、".join(details) + "）")
        if hidden_ok:
            warning += "；其余窗口已安全隐藏"
        return warning + "；请立即关闭助手或检查系统权限。"
    return ("警告：防截屏保护恢复失败（" + "、".join(labels)
            + "），已隐藏未受保护的悬浮窗；请重启助手或检查系统权限。")


def sync_jev_match_memory(memory, catalog, scan, *, owned_augments=(), target_comp=None,
                          excluded_comps=(), find_comp=None):
    """Synchronise Jev-only match memory from verified rule-decision state."""
    scan = scan or {}
    stage = scan.get("stage")
    memory.record_snapshot(stage=stage, hp=scan.get("hp"), gold=scan.get("gold"),
                           level=scan.get("level"), streak=scan.get("streak"))
    names = {aid: (catalog.display_name(aid) if catalog else aid) for aid in owned_augments}
    memory.sync_augments(list(owned_augments), names)
    if target_comp:
        comp = find_comp(catalog, target_comp) if (catalog and find_comp) else None
        comp_name = (comp or {}).get("name") or target_comp
        memory.set_core_comp(target_comp, name=comp_name, stage=stage,
                             abandon_reason="切换锁阵目标")
    else:
        memory.clear_core_comp(reason="解除锁阵", stage=stage)
    for cid in sorted(excluded_comps):
        comp = find_comp(catalog, cid) if (catalog and find_comp) else None
        memory.abandon_comp(cid, "玩家排除同行", name=(comp or {}).get("name") or cid,
                            stage=stage)
    return True


def decide_scan_interval(*, confirming=False, active_aug_session=None,
                         in_artifact_modal=False, in_aug_burst=False,
                         empty_scan_streak=0, stage=""):
    """Compute the auto-scan cadence for the main loop without touching UI state."""
    if confirming:
        return 1.0
    if active_aug_session is not None:
        choices = active_aug_session.get("choices") or []
        has_blank_slot = any(not c for c in choices)
        return 0.75 if has_blank_slot else 1.2
    if in_artifact_modal or in_aug_burst:
        return 1.2
    if int(empty_scan_streak or 0) >= 3:
        return 6.5
    if str(stage or "").startswith("1-"):
        return 3.0
    return 5.0


def _is_valid_shop_fingerprint(value):
    """Accept only a real 2-D numeric numpy ndarray fingerprint (no duck-typed shape)."""
    if value is None:
        return False
    cls = type(value)
    if cls.__name__ != "ndarray" or cls.__module__.split(".")[0] != "numpy":
        return False
    shape = getattr(value, "shape", None)
    if not isinstance(shape, tuple) or len(shape) != 2:
        return False
    if not all(type(dim) is int and dim > 0 for dim in shape):
        return False
    dtype = getattr(value, "dtype", None)
    if dtype is None or getattr(dtype, "kind", None) not in ("i", "u", "f"):
        return False
    try:
        size = int(value.size)
    except (TypeError, ValueError, OverflowError):
        return False
    return size > 0


def validate_shop_scan_result(item_tuple):
    """Validate a shop-OCR queue entry before it may touch fingerprint/board state.

    Malformed entries (non-sequence, wrong arity, wrong slot count/types, bad raw
    labels, bad layout/fingerprint or bad upgrade-ready flags) fail closed and
    return ``None`` so callers discard them without side effects.
    """
    if not isinstance(item_tuple, (tuple, list)):
        return None
    if len(item_tuple) not in (6, 7):
        return None
    if len(item_tuple) == 7:
        shop_units, shop_raw, fp_or_layout, elapsed, generation, error, upgrade = item_tuple
    else:
        shop_units, shop_raw, fp_or_layout, elapsed, generation, error = item_tuple
        upgrade = None
    if type(generation) is not int:
        return None
    if type(elapsed) not in (int, float) or isinstance(elapsed, bool):
        return None
    try:
        elapsed_value = float(elapsed)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(elapsed_value) or elapsed_value < 0:
        return None
    if error is not None:
        if type(error) is not str or not error:
            return None
        if shop_units is not None or shop_raw is not None or fp_or_layout is not None:
            return None
        if upgrade is not None:
            return None
        return ShopScanPayload((), (), None, "pvp", elapsed_value, generation, error, None)
    if not isinstance(shop_units, (list, tuple)) or len(shop_units) != 5:
        return None
    units = []
    for unit in shop_units:
        if unit is None:
            units.append(None)
        elif type(unit) is str and unit.strip():
            units.append(unit)
        else:
            return None
    if not isinstance(shop_raw, (list, tuple)) or len(shop_raw) != 5:
        return None
    raw = []
    for label in shop_raw:
        if type(label) is not str:
            return None
        raw.append(label)
    if fp_or_layout is None:
        fingerprint = None
        layout = "pvp"
    elif type(fp_or_layout) is str:
        if fp_or_layout != "pvp":
            return None
        fingerprint = None
        layout = "pvp"
    elif _is_valid_shop_fingerprint(fp_or_layout):
        fingerprint = fp_or_layout
        layout = "pvp"
    else:
        return None
    if upgrade is not None:
        if not isinstance(upgrade, (list, tuple)) or len(upgrade) != 5:
            return None
        if not all(type(flag) is bool for flag in upgrade):
            return None
        upgrade = tuple(upgrade)
    return ShopScanPayload(
        tuple(units), tuple(raw), fingerprint, layout, elapsed_value,
        generation, None, upgrade,
    )


def _new_match_from_epochs(previous_match, previous_epoch, match, current_epoch, paused):
    if type(previous_epoch) is int and type(current_epoch) is int:
        return bool(current_epoch != previous_epoch and match is not None)
    return bool(match is not None and match != previous_match and not paused)


def decide_session_change(
    previous_match, previous_paused, previous_epoch,
    match, paused, current_epoch, uncertain, *,
    phase_if_active=Phase.CAPTURE,
):
    """Pure decision table for a session-tracker poll change.

    Returns ``None`` when ``(match, paused)`` did not change.  Budget reset is
    tied strictly to a genuinely new match (epoch change / new unsettled match),
    while same-match pauses/uncertainty only invalidate old responses.
    """
    if (previous_match, previous_paused) == (match, paused):
        return None
    new_match = _new_match_from_epochs(
        previous_match, previous_epoch, match, current_epoch, paused)
    uncertain = bool(uncertain)
    paused = bool(paused)
    if uncertain:
        phase = Phase.UNCERTAIN
    elif paused:
        phase = Phase.PAUSED
    else:
        phase = phase_if_active
    uncertain_in_match = bool(uncertain and match)
    under_session_pause = bool(paused or match)
    # Status text mirrors the Qt shell messages verbatim.
    status = ""
    if under_session_pause:
        if uncertain_in_match:
            status = "對局日誌暫時無法讀取，已暫停雲端建議與盤面掃描，恢復後繼續。"
        elif paused:
            status = "已暂停大厅与结算页扫描，进入对局后自动恢复。"
    lobby_pause = bool(paused and not uncertain_in_match)
    reset_progress = bool(new_match and not paused and match)
    return SessionDecision(
        phase=phase,
        paused=paused,
        uncertain=uncertain,
        new_match=new_match,
        reset_budget=new_match,
        invalidate_jev=not new_match,
        begin_memory=new_match,
        invalidate_memory=not new_match,
        bump_generation=under_session_pause,
        close_game_frames=under_session_pause,
        reset_shop_retry=under_session_pause,
        uncertain_in_match=uncertain_in_match,
        clear_scan=bool(lobby_pause or reset_progress),
        reset_progress=reset_progress,
        save_active_state=lobby_pause,
        set_lobby_gap=lobby_pause,
        reset_auto_attempt=reset_progress,
        status=status,
    )


class DecisionPipeline:
    """Lightweight explicit state machine used by the Qt shell.

    The object owns phase transitions plus the bounded self-verify retry budget.
    Domain state (catalog, OCR results, widgets) stays in the shell; all methods
    here are deterministic and accept plain Python values.
    """

    def __init__(self, *, initial_phase=Phase.PAUSED):
        self.phase = initial_phase
        self.paused = False
        self.uncertain = False
        self.match_active = False
        self._shop_retry_pending = False
        self._shop_retry_attempts = 0
        self.last_session_decision = None
        self.last_render = None
        self.transitions = deque(maxlen=MAX_PHASE_HISTORY)
        self.jev_gate_hits = 0
        self.jev_dispatches = 0

    # -- phase helpers ---------------------------------------------------
    def _set_phase(self, phase):
        self.phase = phase
        if not self.transitions or self.transitions[-1] != phase:
            self.transitions.append(phase)
        return phase

    def set_session_state(self, *, paused=False, uncertain=False, match_active=False, phase=None):
        """Synchronise session flags without clobbering an active recognition phase."""
        old_paused, old_uncertain = self.paused, self.uncertain
        self.paused = bool(paused)
        self.uncertain = bool(uncertain)
        self.match_active = bool(match_active)
        if phase is not None:
            return self._set_phase(phase)
        if self.uncertain:
            return self._set_phase(Phase.UNCERTAIN)
        if self.paused:
            return self._set_phase(Phase.PAUSED)
        if old_paused != self.paused or old_uncertain != self.uncertain or self.phase in (Phase.PAUSED, Phase.UNCERTAIN):
            return self._set_phase(Phase.CAPTURE)
        return self.phase

    def apply_session_change(
        self,
        previous_match, previous_paused, previous_epoch,
        match, paused, current_epoch, uncertain,
    ):
        decision = decide_session_change(
            previous_match, previous_paused, previous_epoch,
            match, paused, current_epoch, uncertain,
        )
        if decision is None:
            # Keep flags coherent even when the poll produced no transition.
            self.paused = bool(paused)
            self.uncertain = bool(uncertain)
            self.match_active = bool(match)
            return None
        self.paused = decision.paused
        self.uncertain = decision.uncertain
        self.match_active = bool(match)
        self._set_phase(decision.phase)
        if decision.reset_shop_retry:
            self.reset_shop_retry()
        self.last_session_decision = decision
        return decision

    def capture_allowed(self, *, paused=None, uncertain=None, mark=True):
        p = self.paused if paused is None else bool(paused)
        u = self.uncertain if uncertain is None else bool(uncertain)
        self.paused = p
        self.uncertain = u
        if u:
            self._set_phase(Phase.UNCERTAIN)
            return False
        if p:
            self._set_phase(Phase.PAUSED)
            return False
        if mark:
            self._set_phase(Phase.CAPTURE)
        return True

    def begin_capture(self):
        if self.paused or self.uncertain:
            self._set_phase(Phase.UNCERTAIN if self.uncertain else Phase.PAUSED)
            return False
        self._set_phase(Phase.CAPTURE)
        return True

    def begin_ocr(self):
        self._set_phase(Phase.OCR_SCAN)
        return self.phase

    def begin_self_verify(self):
        self._set_phase(Phase.SELF_VERIFY)
        return self.phase

    def begin_rule_decide(self):
        self._set_phase(Phase.RULE_DECIDE)
        return self.phase

    def mark_jev_trigger(self):
        self._set_phase(Phase.JEV_TRIGGER)
        return self.phase

    def render(self, *, rendered=False, should_show=False, jev_triggered=False,
               jev_gate_hit=None, jev_dispatched=False,
               warning="", payload_present=False):
        # Keep the circuit-breaker phase visible while paused/uncertain; active
        # frames finish in the explicit RENDER phase.
        if self.uncertain:
            final_phase = Phase.UNCERTAIN
        elif self.paused:
            final_phase = Phase.PAUSED
        else:
            final_phase = Phase.RENDER
        self._set_phase(final_phase)
        gate_hit = bool(jev_triggered if jev_gate_hit is None else jev_gate_hit)
        dispatched = bool(jev_dispatched)
        if dispatched:
            self.jev_dispatches += 1
        result = RenderResult(
            phase=final_phase,
            rendered=bool(rendered),
            should_show=bool(should_show),
            jev_triggered=gate_hit,
            warning=str(warning or ""),
            payload_present=bool(payload_present),
            has_capture_warning=bool(warning and "警告" in str(warning)),
            jev_gate_hit=gate_hit,
            jev_dispatched=dispatched,
        )
        self.last_render = result
        return result

    # -- self verify: frame guard ---------------------------------------
    def verify_frame(self, scan, trigger, prev_scan, *, now_ts, empty_streak=0,
                     pending_scout_ts=0.0):
        self.begin_self_verify()
        empty_streak = int(empty_streak or 0)
        pending_scout_ts = float(pending_scout_ts or 0.0)
        if trigger == "auto" and is_empty_lobby_frame(scan):
            empty_streak += 1
            if empty_streak >= 2:
                return FrameVerifyDecision(
                    skip=True,
                    reason="empty_lobby",
                    empty_streak=empty_streak,
                    pending_scout_ts=pending_scout_ts,
                    saw_lobby_gap=True,
                    record_empty=True,
                )
        else:
            empty_streak = 0
        if trigger == "auto" and is_suspected_scout_frame(prev_scan, scan):
            if not pending_scout_ts or (now_ts - pending_scout_ts) > 12.0:
                return FrameVerifyDecision(
                    skip=True,
                    reason="scout",
                    empty_streak=empty_streak,
                    pending_scout_ts=now_ts,
                    record_scout=True,
                )
        return FrameVerifyDecision(
            skip=False,
            empty_streak=empty_streak,
            pending_scout_ts=0.0,
        )

    # -- self verify: shop OCR empty bypass -----------------------------
    @property
    def shop_retry_pending(self):
        return bool(self._shop_retry_pending)

    def reset_shop_retry(self):
        self._shop_retry_pending = False
        self._shop_retry_attempts = 0

    def consume_shop_retry(self):
        consumed = bool(self._shop_retry_pending)
        self._shop_retry_pending = False
        return consumed

    def verify_shop_ocr(self, shop_units, previous_shop_units, *, session_active):
        """Allow at most one fingerprint-bypass retry when a live shop goes blank.

        Abnormal/malformed shop payloads fail closed (treated as blank) and can
        never raise or trigger unbounded retries.
        """
        self.begin_self_verify()
        malformed = not isinstance(shop_units, (list, tuple))
        units = list(shop_units) if not malformed else []
        prev = list(previous_shop_units) if isinstance(previous_shop_units, (list, tuple)) else []
        blank = not any(units)
        prev_any = any(prev)
        retry_allowed = False
        if malformed:
            # Abnormal OCR payloads fail closed without spending the bypass budget.
            self._shop_retry_pending = False
            return ShopVerifyDecision(
                retry_allowed=False,
                blank=True,
                previous_had_items=prev_any,
                changed=False,
                retry_attempts=self._shop_retry_attempts,
            )
        if session_active and blank and prev_any and self._shop_retry_attempts < 1:
            self._shop_retry_attempts += 1
            self._shop_retry_pending = True
            retry_allowed = True
        else:
            self._shop_retry_pending = False
            if not blank:
                self._shop_retry_attempts = 0
            elif not prev_any:
                # Blank persisted (or no full shop existed): clear budget so a
                # repeated identical fingerprint can never loop forever.
                self._shop_retry_attempts = 0
        return ShopVerifyDecision(
            retry_allowed=retry_allowed,
            blank=blank,
            previous_had_items=prev_any,
            changed=(units != prev),
            retry_attempts=self._shop_retry_attempts,
        )

    # -- Jev turning-point trigger gate ---------------------------------
    def decide_jev_trigger(
        self, *, runtime_enabled, uncertain=False, paused=False,
        should_show=False, active=False, has_match=False,
        live_scan_matches=False, scan_age=None, max_age=10.0,
    ):
        if not runtime_enabled:
            return JevTriggerDecision(False, "runtime_disabled")
        if uncertain:
            return JevTriggerDecision(False, "uncertain")
        if paused:
            return JevTriggerDecision(False, "paused")
        if not should_show:
            return JevTriggerDecision(False, "not_visible")
        if not active:
            return JevTriggerDecision(False, "inactive_window")
        if not has_match:
            return JevTriggerDecision(False, "no_match")
        if not live_scan_matches:
            return JevTriggerDecision(False, "stale_scan")
        if scan_age is None:
            return JevTriggerDecision(False, "scan_too_old")
        try:
            age_value = float(scan_age)
            max_age_value = float(max_age)
        except (TypeError, ValueError, OverflowError):
            return JevTriggerDecision(False, "scan_too_old")
        if (not math.isfinite(age_value) or not math.isfinite(max_age_value)
                or not (0 <= age_value < max_age_value)):
            return JevTriggerDecision(False, "scan_too_old")
        self.mark_jev_trigger()
        self.jev_gate_hits += 1
        return JevTriggerDecision(True, "allowed")
