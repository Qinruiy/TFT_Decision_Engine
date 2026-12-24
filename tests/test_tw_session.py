import json
from types import SimpleNamespace
from unittest.mock import Mock

from tft_assistant.tw_session import SessionTracker
from tft_assistant.qt_ui.app import QtApp
from tft_assistant.data import DataStore
from tft_assistant.board_scanner import _resolve_shop_champion


def marker(phase, minute=10):
    return (f'[2026.12.23-17.{minute:02}.19:315][ 45]TFT: [Client] TFTLobbySubsystem_123: '
            f'Entering LobbyState[ETFTLobbyState::{phase}]\r\n').encode()


def test_log_session_and_rotation(tmp_path):
    log = tmp_path/'TFT.log'
    tracker = SessionTracker(log)
    assert tracker.poll() is None and not tracker.paused
    log.write_bytes(marker('Matchmaking') + marker('InGame')[:-2])
    assert tracker.poll() == 'Matchmaking' and tracker.paused
    with log.open('ab') as f:
        f.write(b'\r\n')
    assert tracker.poll() == 'InGame' and not tracker.paused
    original = tracker.match
    with log.open('ab') as f:
        f.write(marker('InGame', 11))
    tracker.poll()
    assert original and tracker.match == original
    with log.open('ab') as f:
        f.write(marker('EndOfGameSummary', 30))
    assert tracker.poll() == 'EndOfGameSummary' and tracker.paused and tracker.match is None
    log.write_bytes(marker('InGame', 42))
    assert tracker.poll() == 'InGame' and tracker.match != original


def test_session_bound_restore(tmp_path, monkeypatch):
    monkeypatch.setenv('QT_QPA_PLATFORM', 'windows')
    path = tmp_path/'state.json'
    win = Mock(catalog=DataStore().load(), session=SimpleNamespace(match='first'),
               owned_augments=['DA_CommerceCore'], unlocked_champions=set(), last_board_scan={'stage':'4-2'})
    win._active_match_state_path.return_value = path
    QtApp._save_active_match_state(win)
    assert json.loads(path.read_text('utf8'))['session_start'] == 'first'
    win.owned_augments = []
    for key in (None, 'second'):
        win.session.match = key
        QtApp._restore_active_match_state(win)
        assert not win.owned_augments
    win.session.match = 'first'
    QtApp._restore_active_match_state(win)
    assert win.owned_augments == ['DA_CommerceCore']
    win.session.match = None
    QtApp._save_active_match_state(win)
    assert not path.exists()


def test_no_blind_pillar_import():
    import time
    win = Mock(session=object(), _pending_aug_pick=None, _pillar_confirm_votes={},
               owned_augments=['DA_GiantAndMighty'], _user_removed_augments=set(),
               last_board_scan={'stage': '4-2'})
    def sync(*picks):
        QtApp._sync_pillar_augments(win, list(picks), object(), non_combat_evidence=True)
    for _ in range(4):
        sync('DA_19_JazzCirclet', 'DA_19_JazzCrown')
    assert win.owned_augments == ['DA_GiantAndMighty']
    win._pending_aug_pick = {'stage':'4-2','choices':['DA_CommerceCore','DA_DangerousDuetIII'],
                             'closed_at': time.monotonic()}
    sync('DA_CommerceCore', 'DA_DangerousDuetIII')
    sync('DA_CommerceCore')
    sync()
    sync('DA_CommerceCore')
    assert len(win.owned_augments) == 1
    sync('DA_CommerceCore', 'DA_19_JazzCrown')
    assert win.owned_augments == ['DA_GiantAndMighty','DA_CommerceCore']
    assert win._pending_aug_pick is None


def test_pillar_probe_rejects_stale_and_requires_two_frames(monkeypatch):
    import time
    from queue import SimpleQueue
    from tft_assistant.qt_ui import app
    monkeypatch.setattr(app.capture, 'is_foreground', lambda w: True)
    pending = dict(stage='3-2', choices=['A', 'B', 'C'], closed_at=time.monotonic())
    ok_result = {'augments': ['B'], 'slots': [], 'frame_ok': True,
                 'same_frame_non_combat': True, 'in_combat': False}
    win = Mock(_pillar_results=SimpleQueue(), _pillar_confirm_votes={}, _pending_aug_pick=pending,
               session=SimpleNamespace(paused=False), capture_generation=7, closed=False,
               _active_aug_session=None, owned_augments=[], _user_removed_augments=set(),
               last_board_scan={'stage': '3-2'})
    win._sync_pillar_augments = lambda *a, **k: QtApp._sync_pillar_augments(win, *a, **k)
    def drain(gen, session):
        win._pillar_results.put((gen, session, object(), dict(ok_result)))
        QtApp._drain_pillar_checks(win)
    drain(6, pending)
    drain(7, dict(pending))
    assert win._pillar_confirm_votes == {}
    drain(7, pending)
    assert win.owned_augments == []
    drain(7, pending)
    assert win.owned_augments == ['B']
    assert win._pending_aug_pick is None


def test_end_of_game_then_next_match(tmp_path):
    log = tmp_path/'TFT.log'
    log.write_bytes(marker('InGame'))
    win = Mock(session=SessionTracker(log), capture_generation=7, closed=False)
    win.session.poll()
    with log.open('ab') as f:
        f.write(marker('EndOfGameInterstitial', 25) + marker('EndOfGameSummary', 25))
    QtApp._poll_session(win)
    assert win.capture_generation == 8 and win.session.paused
    win.game_frames.close.assert_called_once()
    win.clear_board_scan.assert_called_once()
    QtApp.shop_tick(win)
    QtApp.scan_current_board(win, 'auto')
    win._start_board_scan.assert_not_called()
    with log.open('ab') as f:
        f.write(marker('Frontend', 26) + marker('InGame', 32))
    QtApp._poll_session(win)
    assert not win.session.paused and win.capture_generation == 9
    win._reset_match_progress.assert_called_once_with(reason='auto_new_match')


def test_empty_shop_retries_unchanged_frame_once(monkeypatch):
    from queue import Queue
    from PIL import Image
    from tft_assistant.qt_ui import app
    win = Mock(session=SimpleNamespace(paused=False), closed=False, board_scan_busy=False,
               shop_scan_busy=False, busy=False, overlay_enabled=True, _active_aug_session=None,
               overlay_prefs={}, _shop_retry=False, _last_shop_fingerprint=None,
               capture_generation=1, shop_scan_results=Queue(), unlocked_champions=set(),
               windows=[object()], last_board_scan={'stage':'3-2', 'shop_units':['DA_Yone19']*5})
    win.window_picker.currentIndex.return_value = 0
    scanner = win._get_board_scanner.return_value
    scanner.scan_shop_strip.return_value = {'shop_units':[None]*5, 'shop_raw':['']*5, 'elapsed_ms':5}
    monkeypatch.setattr(app.capture, 'is_foreground', lambda window: True)
    monkeypatch.setattr(app.capture, 'capture_subrect', lambda *args: (Image.new('RGB',(640,120)),(1280,720)))
    monkeypatch.setattr(app.threading, 'Thread', lambda target, **kw: SimpleNamespace(start=target))
    for _ in range(5):
        QtApp.shop_tick(win)
        QtApp.drain_shop_scan(win)
    assert scanner.scan_shop_strip.call_count == 2
    assert win.last_board_scan['shop_units'] == [None]*5


def test_tw_locked_roster_survives_hidden_panel_and_replaces_swaps():
    from tft_assistant.board_directions import BoardScanStabilizer
    tracker = BoardScanStabilizer(roster_ttl=150)
    def scan(t, ids='', side='unknown'):
        return tracker.stabilize(dict(level=3, recap_side=side,
            recap_units=[{'id': uid} for uid in ids]), now_ts=t)
    assert scan(0, 'abc')['roster_ids'] == list('abc')
    assert scan(40)['roster_cached']
    assert scan(60, 'ab')['roster_ids'] == list('abc')
    assert scan(80, 'xyz', 'opponent')['roster_ids'] == list('abc')
    assert 'roster_ids' not in scan(151)
    scan(160, 'abc')
    assert scan(165, 'abd')['roster_ids'] == list('abd')
    tracker.reset()
    assert 'roster_ids' not in scan(170)


def test_tw_shop_real_ocr_variants(monkeypatch):
    monkeypatch.setenv('TDE_TW', '1')
    catalog = DataStore().load()
    for sep in ('·', '．', '.', ''):
        assert _resolve_shop_champion('睿娜妲'+sep+'格萊斯克', catalog) == 'DA_RenataGlasc19'
    for name in ('犽凝','牙凝','狂凝'):
        assert _resolve_shop_champion(name, catalog) == 'DA_Yone19'
    assert _resolve_shop_champion('逆命：.', catalog) == 'DA_TwistedFate19'
    assert _resolve_shop_champion('好運', catalog) == 'DA_MissFortune19'
    assert _resolve_shop_champion('凱莎厂', catalog) == 'DA_Kaisa19'
    for text in ('凝', '凱', '1', 'KO', '_', ''):
        assert _resolve_shop_champion(text, catalog) is None


def test_exit_augment_view_preserves_pending_pick_capture_and_pillar_confirms(monkeypatch):
    from tft_assistant.qt_ui import app as app_module

    records = []
    monkeypatch.setattr(app_module.debug, "record", lambda event, **kw: records.append((event, kw)))
    choices = ["DA_EarlyLearnings", "DA_HeartOfSteel", "DA_Pentakill19_GatheringStorm"]
    session = {
        "choices": list(choices), "stage": "2-1",
        "clicked_slot": None, "clicked_ts": 0.0,
        "last_stable_slot": 0, "last_stable_ts": 0.0,
    }
    win = SimpleNamespace(
        session=object(), last_augment_comparison={"choice": "x"}, _active_aug_session=session,
        _pending_aug_pick=None, _pillar_confirm_votes={}, owned_augments=[],
        _user_removed_augments=set(),
        last_board_scan={"stage": "2-1", "augment_choices": list(choices), "augment_comparison": {}},
        state=SimpleNamespace(augments=[]), _last_auto_aug_round=None,
        _save_active_match_state=lambda: None, last_direction_sig=("x",),
        update_overlay=lambda: None, set_status=lambda message: None,
    )
    QtApp.exit_augment_view(win)
    assert win.last_augment_comparison is None
    assert win._active_aug_session is session
    assert "augment_choices" not in win.last_board_scan
    assert "augment_comparison" not in win.last_board_scan
    assert any(event == "augment.view_exited" and kw.get("kept_active") for event, kw in records)

    # Modal closed between scans: preserved session must resolve to a conservative pending pick.
    QtApp._resolve_pending_augment_choice(win, {"pillar_augments": []})
    assert win._active_aug_session is None
    pending = win._pending_aug_pick
    assert pending and pending["stage"] == "2-1"
    assert set(pending["choices"]) == set(choices)
    assert win.owned_augments == []
    assert any(event == "augment.session_closed_unconfirmed" for event, _ in records)

    # One pedestal frame is not enough; two consecutive frames confirm the unresolved pick.
    QtApp._sync_pillar_augments(win, ["DA_HeartOfSteel"], object(), non_combat_evidence=True)
    assert win.owned_augments == []
    assert win._pillar_confirm_votes == {"DA_HeartOfSteel": 1}
    QtApp._sync_pillar_augments(win, ["DA_HeartOfSteel"], object(), non_combat_evidence=True)
    assert win.owned_augments == ["DA_HeartOfSteel"]
    assert win._pending_aug_pick is None
    assert any(event == "augment.pillar_confirmed" and kw.get("picked") == "DA_HeartOfSteel"
               for event, kw in records)


def test_pending_3_2_choice_confirms_after_stage_advance_within_window(monkeypatch):
    import time
    from tft_assistant.qt_ui import app as app_module

    records = []
    monkeypatch.setattr(app_module.debug, "record", lambda event, **kw: records.append((event, kw)))
    choices = ["DA_SpiritOfRedemption", "DA_MoneyHungryPlus", "DA_HeroicGrabBagPlus"]
    pending = {"choices": list(choices), "stage": "3-2", "closed_at": time.monotonic() - 67.0}
    win = SimpleNamespace(
        session=object(), _pending_aug_pick=pending, _pillar_confirm_votes={},
        owned_augments=[], _user_removed_augments=set(),
        last_board_scan={"stage": "3-3"},
        state=SimpleNamespace(augments=[]), _last_auto_aug_round=None,
        _save_active_match_state=lambda: None, last_direction_sig=None,
    )
    # Empty pedestal frames on 3-2 log diagnostics without fabricating a pick.
    QtApp._sync_pillar_augments(win, [], object(), probe_slots=[], non_combat_evidence=True)
    assert win.owned_augments == []
    assert win._pending_aug_pick is pending
    assert any(event == "augment.confirm_check" and kw.get("matches") == [] for event, kw in records)

    # Next prep (3-3) exposes the already-picked icon on the pedestal; two votes confirm it.
    QtApp._sync_pillar_augments(win, ["DA_MoneyHungryPlus"], object(), non_combat_evidence=True)
    assert win.owned_augments == []
    QtApp._sync_pillar_augments(win, ["DA_MoneyHungryPlus"], object(), non_combat_evidence=True)
    assert win.owned_augments == ["DA_MoneyHungryPlus"]
    assert win._pending_aug_pick is None
    assert any(event == "augment.confirm_check" and kw.get("matches") == ["DA_MoneyHungryPlus"]
               for event, kw in records)
    assert any(event == "augment.pillar_confirmed" and kw.get("picked") == "DA_MoneyHungryPlus"
               for event, kw in records)


def test_pending_confirmation_window_combat_and_uniqueness_guards(monkeypatch):
    import time
    from tft_assistant.qt_ui import app as app_module

    records = []
    monkeypatch.setattr(app_module.debug, "record", lambda event, **kw: records.append((event, kw)))
    choices = ["DA_A", "DA_B", "DA_C"]
    now = time.monotonic()

    def make_win(age, owned=None):
        return SimpleNamespace(
            session=object(),
            _pending_aug_pick={"choices": list(choices), "stage": "3-2", "closed_at": now - age},
            _pillar_confirm_votes={}, owned_augments=list(owned or []),
            _user_removed_augments=set(), last_board_scan={"stage": "3-3"},
            state=SimpleNamespace(augments=[]), _last_auto_aug_round=None,
            _save_active_match_state=lambda: None, last_direction_sig=None,
        )

    # Expired pending pick (>120s) never confirms even if icon is seen repeatedly.
    expired = make_win(121.0)
    for _ in range(3):
        QtApp._sync_pillar_augments(expired, ["DA_B"], object(), non_combat_evidence=True)
    assert expired.owned_augments == []
    assert expired._pending_aug_pick is not None

    # Combat remains off-limits even on own-board wait (avoids opponent pedestal confusion).
    combat = make_win(67.0)
    for _ in range(3):
        QtApp._sync_pillar_augments(combat, ["DA_B"], object(), in_combat=True, non_combat_evidence=True)
    assert combat.owned_augments == []
    assert combat._pillar_confirm_votes == {}

    # Multiple distinct candidates matched at once never confirm.
    ambiguous = make_win(5.0)
    for _ in range(3):
        QtApp._sync_pillar_augments(ambiguous, ["DA_B", "DA_C"], object(), non_combat_evidence=True)
    assert ambiguous.owned_augments == []
    assert ambiguous._pillar_confirm_votes == {}

    # Already owned / user-removed candidates are excluded from offered_matches.
    owned = make_win(5.0, owned=["DA_B"])
    for _ in range(3):
        QtApp._sync_pillar_augments(owned, ["DA_B"], object(), non_combat_evidence=True)
    assert owned.owned_augments == ["DA_B"]

    # Candidate hint helper keeps choices only inside the window (active session always keeps them).
    assert app_module._pending_confirmation_choices(
        {"choices": choices, "closed_at": now - 67.0}, now=now) == tuple(choices)
    assert app_module._pending_confirmation_choices(
        {"choices": choices, "closed_at": now - 121.0}, now=now) == ()
    assert app_module._pending_confirmation_choices(
        {"choices": ["A", ""], "closed_at": now - 121.0}, active_session=True, now=now) == ("A",)


def test_start_board_scan_passes_cross_stage_pending_choices_as_pillar_hints(monkeypatch):
    import time
    from queue import Queue
    from PIL import Image
    from tft_assistant.qt_ui import app as app_module

    scanner = Mock()
    scanner.scan.return_value = {"stage": "3-3"}
    win = SimpleNamespace(
        board_scan_busy=False, capture_generation=1, _set_busy_bar=lambda visible: None,
        _should_scan_augments=lambda trigger: True, session=object(),
        _active_aug_session=None,
        _pending_aug_pick={"choices": ["A", "B", "C"], "stage": "3-2",
                           "closed_at": time.monotonic() - 67.0},
        last_board_scan={"stage": "3-3"}, set_status=lambda message: None,
        _get_board_scanner=lambda catalog: scanner,
        board_scan_results=Queue(), jev=None,
    )
    monkeypatch.setattr(app_module.threading, "Thread",
                        lambda target, **kw: SimpleNamespace(start=target))
    catalog = object()
    QtApp._start_board_scan(win, Image.new("RGB", (10, 10)), catalog, trigger="auto")
    scan, returned_catalog, generation, restore, trigger, error = win.board_scan_results.get_nowait()
    assert error is None and returned_catalog is catalog and trigger == "auto"
    assert scanner.scan.call_args.kwargs["pillar_choices"] == ("A", "B", "C")


def test_exit_augment_view_ignores_new_clicks_after_freeze(monkeypatch):
    import time
    from tft_assistant.qt_ui import app as app_module

    records = []
    monkeypatch.setattr(app_module.debug, "record", lambda event, **kw: records.append((event, kw)))
    choices = ["DA_EarlyLearnings", "DA_HeartOfSteel", "DA_Pentakill19_GatheringStorm"]
    session = {
        "choices": list(choices), "stage": "2-1", "session_id": "frozen-1",
        "clicked_slot": None, "clicked_ts": 0.0, "click_locked": False,
        "last_stable_slot": None, "last_stable_ts": 0.0,
        "hover_slot": None, "hover_started_ts": 0.0,
        "last_hover_slot": None, "last_hover_ts": 0.0,
    }
    win = SimpleNamespace(
        closed=False, session=object(), _active_aug_session=session,
        _pending_aug_pick=None, _pillar_confirm_votes={}, owned_augments=[],
        _user_removed_augments=set(),
        last_board_scan={"stage": "2-1", "augment_choices": list(choices)},
        state=SimpleNamespace(augments=[]), _last_auto_aug_round=None,
        _save_active_match_state=lambda: None, last_direction_sig=None,
        update_overlay=lambda: None, set_status=lambda message: None,
    )
    QtApp.exit_augment_view(win)
    assert session.get("exited") is True and session.get("frozen") is True
    assert win._augment_view_exited_stage == "2-1"

    # Any post-exit cursor sampling must short-circuit before reading Win32 click state.
    touched = []

    class _FakeUser:
        def GetCursorPos(self, ptr):
            touched.append("cursor")
            ptr._obj.x, ptr._obj.y = 100, 100
            return 1

        def GetAsyncKeyState(self, vk):
            touched.append("key")
            return 0x8000

    monkeypatch.setattr(app_module.ctypes, "windll", SimpleNamespace(user32=_FakeUser()), raising=False)
    QtApp._sample_augment_cursor_slot(win, object())
    assert touched == []
    assert session["clicked_slot"] is None
    assert session["last_stable_slot"] is None
    assert session["last_hover_slot"] is None

    # Even if a click was recorded before exit, a frozen session must not auto-capture via
    # the 25s click window; it only becomes a conservative pending pick for pillar votes.
    session["clicked_slot"] = 1
    session["clicked_ts"] = time.monotonic()
    session["click_locked"] = True
    QtApp._resolve_pending_augment_choice(win, {"pillar_augments": []})
    assert win.owned_augments == []
    pending = win._pending_aug_pick
    assert pending and pending["stage"] == "2-1"
    assert set(pending["choices"]) == set(choices)
    assert any(event == "augment.session_closed_unconfirmed" for event, _ in records)


def test_exit_augment_view_drops_late_reroll_results(monkeypatch):
    import queue
    from tft_assistant.qt_ui import app as app_module

    records = []
    monkeypatch.setattr(app_module.debug, "record", lambda event, **kw: records.append((event, kw)))
    original = ["DA_EarlyLearnings", "DA_HeartOfSteel", "DA_Pentakill19_GatheringStorm"]
    rerolled = ["DA_URF", "DA_MoneyMonsoon", "DA_Pentakill19_GatheringStorm"]
    session = {"choices": list(original), "stage": "2-1", "session_id": "sess-a", "exited": True, "frozen": True}
    win = SimpleNamespace(
        closed=False, capture_generation=7, aug_reroll_busy=True,
        aug_reroll_results=queue.Queue(), _active_aug_session=session,
        _recent_modal_choices=set(),
        last_board_scan={"stage": "2-1", "augment_choices": list(original)},
        last_board_scan_time=0.0, ranking_catalog=None, catalog=None,
        update_overlay=lambda: None,
    )
    # Same generation, same session token, but frozen: late result must be discarded.
    win.aug_reroll_results.put((
        {"augment_choices": rerolled, "augment_readings": [], "aug_raw": {}, "elapsed_ms": 40.0},
        7, 100.0, None, "sess-a",
    ))
    QtApp.drain_aug_reroll_scan(win)
    assert session["choices"] == original
    assert not win.aug_reroll_busy
    assert not any(event == "augment.reroll_fast_scan" for event, _ in records)

    # Active session with a new token must reject a result captured for the old session token.
    active = {"choices": list(original), "stage": "2-1", "session_id": "sess-b", "exited": False}
    win._active_aug_session = active
    win.aug_reroll_busy = True
    win.aug_reroll_results.put((
        {"augment_choices": rerolled, "augment_readings": [], "aug_raw": {}, "elapsed_ms": 40.0},
        7, 101.0, None, "sess-a",
    ))
    QtApp.drain_aug_reroll_scan(win)
    assert active["choices"] == original

    # Matching token + same generation + not frozen is the only path that applies.
    win.aug_reroll_busy = True
    win.aug_reroll_results.put((
        {"augment_choices": rerolled, "augment_readings": [], "aug_raw": {}, "elapsed_ms": 40.0},
        7, 102.0, None, "sess-b",
    ))
    QtApp.drain_aug_reroll_scan(win)
    assert active["choices"] == rerolled
    assert win.last_board_scan["augment_choices"] == rerolled


def _probe_test_win(monkeypatch, pending, *, votes=None, last_in_combat=False):
    from queue import SimpleQueue
    from tft_assistant.qt_ui import app as app_module
    monkeypatch.setattr(app_module.capture, "is_foreground", lambda w: True)
    win = SimpleNamespace(
        _pillar_results=SimpleQueue(), _pillar_busy=True, closed=False, capture_generation=7,
        session=SimpleNamespace(paused=False), _pending_aug_pick=pending,
        _active_aug_session=None, _pillar_confirm_votes=dict(votes or {}),
        owned_augments=[], _user_removed_augments=set(), state=SimpleNamespace(augments=[]),
        catalog=object(), _last_auto_aug_round=None, _save_active_match_state=lambda: None,
        last_direction_sig=None,
        last_board_scan={"stage": "3-2", "in_combat": last_in_combat},
    )
    win._sync_pillar_augments = lambda *a, **k: QtApp._sync_pillar_augments(win, *a, **k)
    return win


def test_probe_failure_or_empty_frame_clears_vote_streak(monkeypatch):
    import time
    from tft_assistant.qt_ui import app as app_module

    pending = {"stage": "3-2", "choices": ["DA_A", "DA_B", "DA_C"], "closed_at": time.monotonic()}
    ok = {"augments": ["DA_B"], "slots": [], "frame_ok": True,
          "same_frame_non_combat": True, "in_combat": False}
    win = _probe_test_win(monkeypatch, pending)
    win._pillar_results.put((7, pending, object(), dict(ok)))
    QtApp._drain_pillar_checks(win)
    assert win._pillar_confirm_votes == {"DA_B": 1}
    assert win.owned_augments == []

    # Probe failure / exception / empty frame returns None -> the streak must reset.
    win._pillar_results.put((7, pending, object(), None))
    QtApp._drain_pillar_checks(win)
    assert win._pillar_confirm_votes == {}
    win._pillar_results.put((7, pending, object(), dict(ok)))
    QtApp._drain_pillar_checks(win)
    assert win._pillar_confirm_votes == {"DA_B": 1}
    assert win.owned_augments == []  # A -> failure -> A must never confirm

    # Explicit failure payload (frame_ok False) also resets votes.
    failed = dict(ok, frame_ok=False)
    win._pillar_results.put((7, pending, object(), failed))
    QtApp._drain_pillar_checks(win)
    assert win._pillar_confirm_votes == {}


def test_probe_requires_same_frame_non_combat_evidence_and_clears_votes(monkeypatch):
    import time
    from tft_assistant.qt_ui import app as app_module

    pending = {"stage": "3-2", "choices": ["DA_A", "DA_B", "DA_C"], "closed_at": time.monotonic()}
    win = _probe_test_win(monkeypatch, pending, last_in_combat=False)
    # Old full-scan in_combat=False must not be reused when probe result carries no same-frame evidence.
    missing_evidence = {"augments": ["DA_B"], "slots": []}
    win._pillar_confirm_votes = {"DA_B": 1}
    win._pillar_results.put((7, pending, object(), missing_evidence))
    QtApp._drain_pillar_checks(win)
    assert win._pillar_confirm_votes == {}
    assert win.owned_augments == []

    # Probe observed combat on the same frame -> no vote even if choices match.
    combat = {"augments": ["DA_B"], "slots": [], "frame_ok": True,
              "same_frame_non_combat": False, "in_combat": True}
    for _ in range(2):
        win._pillar_results.put((7, pending, object(), dict(combat)))
        QtApp._drain_pillar_checks(win)
    assert win._pillar_confirm_votes == {}
    assert win.owned_augments == []

    # frame_ok True but missing same_frame_non_combat flag -> reject and clear.
    partial = {"augments": ["DA_B"], "slots": [], "frame_ok": True, "in_combat": False}
    win._pillar_confirm_votes = {"DA_B": 1}
    win._pillar_results.put((7, pending, object(), partial))
    QtApp._drain_pillar_checks(win)
    assert win._pillar_confirm_votes == {}
    assert win.owned_augments == []

    # Direct sync call without same-frame evidence cannot vote either.
    win._pillar_confirm_votes = {"DA_B": 1}
    QtApp._sync_pillar_augments(win, ["DA_B"], object(), in_combat=False, non_combat_evidence=False)
    assert win._pillar_confirm_votes == {}
    assert win.owned_augments == []


def test_pending_invalid_timestamps_never_confirm(monkeypatch):
    import math
    import time
    from tft_assistant.qt_ui import app as app_module

    now = time.monotonic()
    invalid_values = [
        ("missing", None, False),
        ("none", None, True),
        ("string", "not-a-number", True),
        ("nan", float("nan"), True),
        ("inf", float("inf"), True),
        ("negative_is_inf", float("-inf"), True),
        ("negative", -1.0, True),
        ("bool", True, True),
        ("future", now + 60.0, True),
    ]
    for label, value, include in invalid_values:
        pending = {"stage": "3-2", "choices": ["DA_A", "DA_B", "DA_C"]}
        if include:
            pending["closed_at"] = value
        win = SimpleNamespace(
            session=object(), _pending_aug_pick=pending, _pillar_confirm_votes={"DA_B": 1},
            owned_augments=[], _user_removed_augments=set(), last_board_scan={"stage": "3-3"},
            state=SimpleNamespace(augments=[]), _last_auto_aug_round=None,
            _save_active_match_state=lambda: None, last_direction_sig=None,
        )
        assert app_module._pending_age(pending) is None, label
        assert app_module._pending_confirmation_choices(pending) == (), label
        for _ in range(3):
            QtApp._sync_pillar_augments(win, ["DA_B"], object(), non_combat_evidence=True)
        assert win.owned_augments == [], label
        assert win._pillar_confirm_votes == {}, label
        assert win._pending_aug_pick is pending or win._pending_aug_pick is not None, label


def test_stage1_new_match_and_clear_owned_clean_pending_only_state():
    import time
    from tft_assistant.qt_ui.app import QtApp, _pending_age

    now = time.monotonic()
    pending = {"stage": "3-2", "choices": ["DA_A", "DA_B", "DA_C"], "closed_at": now}
    win = SimpleNamespace(
        last_board_scan={"stage": "5-2", "level": 8},
        _match_peak_stage=(5, 2), _match_peak_level=8,
        _pending_new_hwnd=False, _saw_lobby_gap=False, session=None,
        state=SimpleNamespace(target_comp=None, augments=[]),
        owned_augments=[], unlocked_champions=set(),
        _pending_aug_pick=dict(pending), _active_aug_session=None,
        _pillar_confirm_votes={"DA_B": 1}, _augment_view_exited_stage="3-2",
        _last_auto_aug_round=None, _pending_new_match_streak=0,
        overlay_prefs={"auto_new_match": True}, detected_layout="pvp",
        _save_active_match_state=lambda: None,
        _reset_match_progress=lambda reason: None,
    )
    QtApp._update_match_progress_from_scan(win, {
        "stage": "1-2", "level": 2, "gold": 0, "traits": [],
        "equipped_items": [], "inventory_items": [], "inventory_components": {},
        "recap_units": [], "shop_units": [None] * 5, "elapsed_ms": 10,
    })
    assert win._pending_aug_pick is None
    assert win._pillar_confirm_votes == {}
    assert win._augment_view_exited_stage is None

    # User clears owned augments while only a pending confirmation record exists.
    win2 = SimpleNamespace(
        owned_augments=[], _last_auto_aug_round=None,
        _pending_aug_pick=dict(pending), _pillar_confirm_votes={"DA_B": 1},
        _augment_view_exited_stage="3-2", state=SimpleNamespace(augments=[]),
        _save_active_match_state=lambda: None,
        quick_lookup=Mock(render_list=lambda **k: None),
        quick_lookup_overlay=SimpleNamespace(panel=Mock(render_list=lambda **k: None)),
        update_overlay=lambda: None, set_status=lambda message: None,
    )
    QtApp.clear_owned_augments(win2)
    assert win2._pending_aug_pick is None
    assert win2._pillar_confirm_votes == {}
    assert win2._augment_view_exited_stage is None


def test_exited_augment_view_not_reopened_by_same_round_auto_scan(monkeypatch):
    from tft_assistant.data import DataStore
    from tft_assistant.qt_ui import app as app_module

    records = []
    monkeypatch.setattr(app_module.debug, "record", lambda event, **kw: records.append((event, kw)))
    catalog = DataStore().load()
    choices = list(catalog.entities["augments"].keys())[:3]
    session = {"choices": list(choices), "stage": "2-1", "session_id": "sess-x", "exited": True, "frozen": True}
    win = SimpleNamespace(
        last_board_scan={"stage": "2-1", "augment_choices": list(choices)},
        last_augment_comparison={"stale": True}, _active_aug_session=session,
        _augment_view_exited_stage="2-1", _pending_aug_pick=None, _pillar_confirm_votes={},
        _recent_modal_choices=set(), _last_auto_aug_round=None,
        owned_augments=[], _user_removed_augments=set(),
        state=SimpleNamespace(target_comp=None, augments=[]),
        session=object(),
        _active_allowed_comps=lambda: None,
        _active_augment_target=lambda catalog, scan=None: None,
        quick_lookup=Mock(), quick_lookup_overlay=Mock(), augment_dialog=None,
        update_overlay=lambda: None, set_status=lambda message: None,
        _save_active_match_state=lambda: None, last_direction_sig=None,
    )
    stabilized = {"stage": "2-1", "augment_choices": list(choices), "elapsed_ms": 5}
    QtApp._apply_augment_scan(win, stabilized, catalog, False, "auto", 5)
    assert win.last_augment_comparison is None
    assert "augment_choices" not in stabilized
    assert "augment_choices" not in win.last_board_scan
    assert win._active_aug_session is session
    assert session.get("exited") is True
    assert win._augment_view_exited_stage == "2-1"
    assert any(event == "augment.view_suppressed" for event, _ in records)

    # Explicit re-entry (manual hotkey scan) unfreezes and rotates the session token.
    reentered = {"stage": "2-1", "augment_choices": list(choices), "elapsed_ms": 5}
    QtApp._apply_augment_scan(win, reentered, catalog, False, "hotkey", 5)
    assert win.last_augment_comparison is not None
    assert win._augment_view_exited_stage is None
    assert session.get("exited") is False
    assert session.get("frozen") is False
    assert session.get("session_id") != "sess-x"


def test_probe_pillar_captures_full_frame_combat_evidence(monkeypatch):
    from queue import SimpleQueue
    from PIL import Image
    from tft_assistant.qt_ui import app as app_module

    monkeypatch.setattr(app_module.capture, "is_foreground", lambda w: True)
    monkeypatch.setattr(app_module.threading, "Thread",
                        lambda target, **kw: SimpleNamespace(start=target))
    calls = []

    def strip(window, box):
        calls.append(box)
        return Image.new("RGB", (640, 360), "grey"), (2560, 1440)

    checked = []
    monkeypatch.setattr(app_module, "has_enemy_healthbars",
                        lambda image: checked.append(image.size) or False)
    pillar = SimpleNamespace(ready=True, read=lambda *a, **k: {"augments": ["DA_B"], "slots": []})
    win = SimpleNamespace(
        window_picker=Mock(currentIndex=lambda: 0),
        windows=[SimpleNamespace(standalone=True, handle=1)],
        board_scanner=SimpleNamespace(pillar=pillar),
        _pillar_busy=False, shop_scan_busy=False, _next_pillar_check=0.0,
        capture_generation=7, _pillar_results=SimpleQueue(),
        game_frames=SimpleNamespace(foreground_strip=strip),
    )
    pending = {"stage": "3-2", "choices": ["DA_A", "DA_B", "DA_C"]}
    QtApp._probe_pillar(win, pending, 100.0)
    assert calls == [(0.0, 0.0, 1.0, 1.0)]
    assert checked == [(640, 360)]
    generation, returned_pending, _, result = win._pillar_results.get_nowait()
    assert generation == 7 and returned_pending is pending
    assert result["frame_ok"] is True
    assert result["same_frame_non_combat"] is True and result["in_combat"] is False
    assert result["augments"] == ["DA_B"]


def _augment_view_scan_win(catalog, choices, **overrides):
    """Build a lightweight QtApp-like object sufficient for augment view scan tests."""
    from types import SimpleNamespace
    from unittest.mock import Mock

    session = {
        "choices": list(choices), "stage": "2-1", "session_id": "sess-1",
        "exited": True, "frozen": True,
        "clicked_slot": 1, "clicked_ts": 123.0, "click_locked": True,
        "last_hover_slot": 1, "last_hover_ts": 123.0,
        "hover_slot": 1, "hover_started_ts": 120.0,
        "last_stable_slot": 1, "last_stable_ts": 123.0,
        "last_reroll_click_ts": 0.0,
    }
    win = SimpleNamespace(
        last_augment_comparison={"stale": True},
        _active_aug_session=session,
        _augment_view_exited_stage="2-1",
        _augment_view_exit_version=1,
        _augment_session_generation=0,
        _pending_aug_pick=None,
        _pillar_confirm_votes={},
        _recent_modal_choices=set(),
        _last_auto_aug_round=None,
        owned_augments=[],
        _user_removed_augments=set(),
        last_board_scan={"stage": "2-1", "augment_choices": list(choices)},
        state=SimpleNamespace(target_comp=None, augments=[]),
        session=object(),
        _active_allowed_comps=lambda: None,
        _active_augment_target=lambda catalog, scan=None: None,
        quick_lookup=Mock(), quick_lookup_overlay=Mock(), augment_dialog=None,
        update_overlay=lambda: None, set_status=lambda message: None,
        _save_active_match_state=lambda: None, last_direction_sig=None,
        catalog=catalog,
    )
    win.__dict__.update(overrides)
    return win


def test_exit_augment_view_same_group_reentry_clears_old_click():
    from tft_assistant.data import DataStore
    from tft_assistant.qt_ui import app as app_module

    catalog = DataStore().load()
    choices = list(catalog.entities["augments"].keys())[:3]
    win = _augment_view_scan_win(catalog, choices)
    session = win._active_aug_session
    old_session_id = session["session_id"]
    stabilized = {"stage": "2-1", "augment_choices": list(choices), "elapsed_ms": 5}
    # Explicit manual re-entry (non-auto trigger, current exit version) unfreezes the same group
    # but must wipe every pre-exit click/hover field so an old click cannot bypass two votes.
    QtApp._apply_augment_scan(win, stabilized, catalog, False, "hotkey", 5, exit_version=1)
    assert session["exited"] is False and session["frozen"] is False
    assert session["session_id"] != old_session_id
    assert session["clicked_slot"] is None and session["clicked_ts"] == 0.0
    assert session["click_locked"] is False
    assert session["last_hover_slot"] is None and session["last_hover_ts"] == 0.0
    assert session["hover_slot"] is None and session["hover_started_ts"] == 0.0
    assert session["last_stable_slot"] is None and session["last_stable_ts"] == 0.0
    assert win.last_augment_comparison is not None

    # Modal closes right after re-entry: no old click -> pending candidate, never auto-captured.
    QtApp._resolve_pending_augment_choice(win, {"pillar_augments": []})
    assert win.owned_augments == []
    pending = win._pending_aug_pick
    assert pending and set(pending["choices"]) == set(choices)
    # Still requires two distinct pillar votes.
    QtApp._sync_pillar_augments(win, [choices[1]], object(), non_combat_evidence=True)
    assert win.owned_augments == []
    assert win._pillar_confirm_votes == {choices[1]: 1}
    QtApp._sync_pillar_augments(win, [choices[1]], object(), non_combat_evidence=True)
    assert win.owned_augments == [choices[1]]


def test_scan_dispatched_before_exit_cannot_unfreeze_on_late_return(monkeypatch):
    import time
    from queue import Queue
    from types import SimpleNamespace
    from unittest.mock import Mock
    from PIL import Image
    from tft_assistant.data import DataStore
    from tft_assistant.qt_ui import app as app_module

    catalog = DataStore().load()
    choices = list(catalog.entities["augments"].keys())[:3]
    win = _augment_view_scan_win(catalog, choices, _augment_view_exited_stage=None,
                                 _augment_view_exit_version=0)
    # Active unfrozen session before the pre-exit full scan was dispatched.
    win._active_aug_session = {
        "choices": list(choices), "stage": "2-1", "session_id": "sess-pre",
        "exited": False, "frozen": False,
        "clicked_slot": None, "clicked_ts": 0.0, "click_locked": False,
        "last_hover_slot": None, "last_hover_ts": 0.0,
        "hover_slot": None, "hover_started_ts": 0.0,
        "last_stable_slot": None, "last_stable_ts": 0.0,
        "last_reroll_click_ts": 0.0,
    }
    scanner = Mock()
    scanner.scan.return_value = {"stage": "2-1", "augment_choices": list(choices), "elapsed_ms": 5}
    win.board_scan_busy = False
    win.capture_generation = 1
    win._set_busy_bar = lambda active: None
    win._should_scan_augments = lambda trigger: True
    win.session = object()
    win._get_board_scanner = lambda cat: scanner
    win.board_scan_results = Queue()
    win.jev = None
    win.cuda = None
    tasks = []
    monkeypatch.setattr(app_module.threading, "Thread",
                        lambda target, **kw: SimpleNamespace(start=lambda: tasks.append(target)))

    # Dispatch a manual (non-auto) full scan BEFORE the player exits the augment view.
    QtApp._start_board_scan(win, Image.new("RGB", (10, 10)), catalog, trigger="hotkey")
    assert win.board_scan_busy is True
    # Player exits while the pre-exit scan is still in flight.
    QtApp.exit_augment_view(win)
    assert win._augment_view_exit_version == 1
    assert win._active_aug_session["frozen"] is True
    assert win._augment_view_exited_stage == "2-1"

    tasks[0]()  # late worker completion
    scan, returned_catalog, generation, restore, trigger, error = win.board_scan_results.get_nowait()
    assert error is None and trigger == "hotkey"
    assert scan["_augment_view_exit_version"] == 0
    exit_version = scan.pop("_augment_view_exit_version")

    # Late pre-exit scan must NOT be treated as an explicit re-entry / unfreeze.
    QtApp._apply_augment_scan(win, scan, catalog, restore, trigger, 5, exit_version=exit_version)
    session = win._active_aug_session
    assert session["exited"] is True and session["frozen"] is True
    assert win._augment_view_exited_stage == "2-1"
    assert win.last_augment_comparison is None
    assert "augment_choices" not in scan
    assert "augment_choices" not in win.last_board_scan


def test_hidden_round_candidate_change_keeps_original_deadline_and_replaces_pending(monkeypatch):
    import time
    from tft_assistant.qt_ui import app as app_module

    records = []
    monkeypatch.setattr(app_module.debug, "record", lambda event, **kw: records.append((event, kw)))
    choices = ["DA_A", "DA_B", "DA_C"]
    switched = ["DA_A", "DA_D", "DA_C"]
    original_closed = time.monotonic() - 100.0
    old_pending = {"choices": list(choices), "stage": "2-1", "closed_at": original_closed, "generation": 0}
    session = {
        "choices": list(choices), "stage": "2-1", "session_id": "sess-x", "exited": True, "frozen": True,
        "clicked_slot": 1, "clicked_ts": 55.0, "click_locked": True,
        "last_hover_slot": 1, "last_hover_ts": 55.0, "hover_slot": 1, "hover_started_ts": 50.0,
        "last_stable_slot": 1, "last_stable_ts": 55.0,
    }
    win = _augment_view_scan_win(
        object(), choices, _active_aug_session=session, _pending_aug_pick=old_pending,
        _pillar_confirm_votes={"DA_B": 1}, _augment_view_exited_stage="2-1",
    )
    QtApp._apply_augment_scan(
        win, {"stage": "2-1", "augment_choices": list(switched), "elapsed_ms": 5},
        object(), False, "auto", 5,
    )
    new_pending = win._pending_aug_pick
    assert new_pending is not None and new_pending is not old_pending
    assert new_pending["choices"] == switched
    assert new_pending["closed_at"] == original_closed  # never renewed to now
    assert win._pillar_confirm_votes == {}
    assert session["choices"] == switched
    assert session["clicked_slot"] is None and session["click_locked"] is False
    assert session["frozen"] is True and win._augment_view_exited_stage == "2-1"

    # Expired original deadline: changing candidates must not revive pending.
    expired = {"choices": list(choices), "stage": "2-1", "closed_at": time.monotonic() - 150.0}
    win._pending_aug_pick = expired
    win._pillar_confirm_votes = {"DA_B": 1}
    QtApp._apply_augment_scan(
        win, {"stage": "2-1", "augment_choices": list(switched), "elapsed_ms": 5},
        object(), False, "auto", 5,
    )
    assert win._pending_aug_pick is None
    assert win._pillar_confirm_votes == {}

    # Missing/invalid original timestamp: also never revived.
    for bad in (float("nan"), None, "bad"):
        pending_bad = {"choices": list(choices), "stage": "2-1"}
        if bad is not None:
            pending_bad["closed_at"] = bad
        win._pending_aug_pick = pending_bad
        win._pillar_confirm_votes = {"DA_B": 1}
        QtApp._apply_augment_scan(
            win, {"stage": "2-1", "augment_choices": list(switched), "elapsed_ms": 5},
            object(), False, "auto", 5,
        )
        assert win._pending_aug_pick is None
        assert win._pillar_confirm_votes == {}


def test_vote_streak_cleared_on_skip_frame_and_full_scan_failure(monkeypatch):
    from queue import Queue
    from types import SimpleNamespace
    from tft_assistant.qt_ui import app as app_module

    records = []
    monkeypatch.setattr(app_module.debug, "record", lambda event, **kw: records.append((event, kw)))
    # 1) Skipped (empty lobby) full-scan frame clears any partial pillar vote streak.
    skip_win = SimpleNamespace(
        _pillar_confirm_votes={"DA_B": 1},
        _empty_scan_streak=1, _pending_scout_ts=0.0, _saw_lobby_gap=False,
        last_board_scan={"stage": "3-2"},
    )
    empty_scan = {
        "stage": None, "level": None, "gold": None, "shop_units": [None] * 5,
        "traits": [], "equipped_items": [], "inventory_items": [],
        "recap_units": [], "augment_choices": [],
    }
    skip_win._should_skip_board_scan_frame = lambda scan, trigger: QtApp._should_skip_board_scan_frame(
        skip_win, scan, trigger)
    QtApp._apply_board_scan(skip_win, dict(empty_scan), object(), False, "auto")
    assert skip_win._pillar_confirm_votes == {}
    assert any(event == "board.idle_frame_skipped" for event, _ in records)

    # 2) Full-scan worker failure in drain clears partial pillar vote streak.
    drain_win = SimpleNamespace(
        _pillar_confirm_votes={"DA_B": 1},
        board_scan_results=Queue(), board_scan_busy=True,
        capture_generation=7, closed=False, hotkey=None,
        _set_busy_bar=lambda active: None,
        drain_shop_scan=lambda: None, drain_aug_reroll_scan=lambda: None,
        _drain_pillar_checks=lambda: None, drain_comp_updates=lambda: None,
        drain_asset_sync=lambda: None, drain_release_check=lambda: None,
        update_overlay=lambda: None, showNormal=lambda: None,
        set_status=lambda message: None,
    )
    drain_win.board_scan_results.put((None, object(), 7, False, "auto", "boom || trace"))
    QtApp.drain(drain_win)
    assert drain_win._pillar_confirm_votes == {}
    assert drain_win.board_scan_busy is False
    assert any(event == "board.scan_failed" and kw.get("trigger") == "auto" for event, kw in records)


def test_clear_owned_augments_invalidates_active_and_does_not_rebuild_pending():
    from types import SimpleNamespace
    from unittest.mock import Mock

    now = 100.0
    active = {
        "choices": ["DA_A", "DA_B", "DA_C"], "stage": "3-2", "session_id": "sess-z",
        "exited": True, "frozen": True,
        "clicked_slot": 1, "clicked_ts": now, "click_locked": True,
        "last_hover_slot": 1, "last_hover_ts": now,
        "hover_slot": 1, "hover_started_ts": now,
        "last_stable_slot": 1, "last_stable_ts": now,
    }
    win = SimpleNamespace(
        owned_augments=["DA_A"], _last_auto_aug_round={"picked": "DA_A"},
        _active_aug_session=active,
        _pending_aug_pick={"choices": ["DA_A", "DA_B"], "stage": "3-2", "closed_at": now},
        _pillar_confirm_votes={"DA_B": 1},
        _augment_view_exited_stage="3-2",
        _augment_view_exit_version=4,
        _augment_session_generation=2,
        state=SimpleNamespace(augments=["DA_A"]),
        session=object(),
        _save_active_match_state=lambda: None,
        quick_lookup=Mock(render_list=lambda **k: None),
        quick_lookup_overlay=SimpleNamespace(panel=Mock(render_list=lambda **k: None)),
        update_overlay=lambda: None, set_status=lambda message: None,
        last_board_scan={"stage": "3-2"},
    )
    QtApp.clear_owned_augments(win)
    assert win.owned_augments == []
    assert win._active_aug_session is None
    assert win._pending_aug_pick is None
    assert win._pillar_confirm_votes == {}
    assert win._augment_view_exited_stage is None
    assert win._augment_session_generation == 3

    # The next card-less frame after clearing must never rebuild a pending record.
    QtApp._resolve_pending_augment_choice(win, {"pillar_augments": []})
    assert win._pending_aug_pick is None
    assert win.owned_augments == []
    # A stale-generation pending object is also rejected by sync/drain guards.
    win._pending_aug_pick = {
        "choices": ["DA_A", "DA_B"], "stage": "3-2", "closed_at": 100.0, "generation": 2,
    }
    win._pillar_confirm_votes = {"DA_B": 1}
    # Use a fresh current-time timestamp; sync still rejects the stale session generation.
    import time as _t
    win._pending_aug_pick["closed_at"] = _t.monotonic()
    QtApp._sync_pillar_augments(win, ["DA_B"], object(), non_combat_evidence=True)
    assert win._pending_aug_pick is None
    assert win._pillar_confirm_votes == {}
    assert win.owned_augments == []


def test_reroll_real_start_no_nameerror_and_late_result_dropped_after_exit(monkeypatch):
    import time
    from queue import Queue
    from types import SimpleNamespace
    from PIL import Image
    from tft_assistant.qt_ui import app as app_module

    records = []
    monkeypatch.setattr(app_module.debug, "record", lambda event, **kw: records.append((event, kw)))
    monkeypatch.setattr(app_module.capture, "is_foreground", lambda window: True)
    original = ["DA_A", "DA_B", "DA_C"]
    rerolled = ["DA_X", "DA_Y", "DA_C"]
    session = {
        "choices": list(original), "stage": "3-2", "session_id": "sess-reroll",
        "exited": False, "frozen": False,
        "clicked_slot": None, "clicked_ts": 0.0, "click_locked": False,
        "last_hover_slot": None, "last_hover_ts": 0.0,
        "hover_slot": None, "hover_started_ts": 0.0,
        "last_stable_slot": None, "last_stable_ts": 0.0,
        "last_reroll_click_ts": 0.0,
    }
    win = SimpleNamespace(
        closed=False, capture_generation=7, aug_reroll_busy=False,
        aug_reroll_results=Queue(), _active_aug_session=session,
        _recent_modal_choices=set(),
        last_board_scan={"stage": "3-2", "augment_choices": list(original)},
        last_board_scan_time=0.0, ranking_catalog=None, catalog=None,
        calibration={},
        window_picker=SimpleNamespace(currentIndex=lambda: 0),
        windows=[SimpleNamespace(standalone=True, handle=1)],
        game_frames=SimpleNamespace(foreground_frame=lambda w: Image.new("RGB", (64, 64), "grey")),
        board_scanner=SimpleNamespace(
            scan_augment_choices_only=lambda img, calibration=None: {
                "augment_choices": list(rerolled), "augment_readings": [],
                "aug_raw": {}, "elapsed_ms": 1.0,
            },
        ),
        update_overlay=lambda: None, set_status=lambda message: None,
        last_augment_comparison=None, _pending_aug_pick=None,
        _augment_view_exited_stage=None, _augment_view_exit_version=0,
        _pillar_confirm_votes={},
    )
    # Real thread launch exercise: copy_context() is defined (no NameError) and result applies.
    QtApp._trigger_augment_reroll_fast_scan(win, 10.0, "sess-reroll")
    assert win.aug_reroll_busy is True
    for _ in range(500):
        if not win.aug_reroll_results.empty():
            break
        time.sleep(0.01)
    assert not win.aug_reroll_results.empty()
    QtApp.drain_aug_reroll_scan(win)
    assert win.aug_reroll_busy is False
    assert session["choices"] == rerolled
    assert any(event == "augment.reroll_fast_scan" for event, _ in records)

    # Second real launch, then user exits before drain: late packet must be dropped.
    session["choices"] = list(original)
    win.last_board_scan["augment_choices"] = list(original)
    records.clear()
    QtApp._trigger_augment_reroll_fast_scan(win, 20.0, "sess-reroll")
    assert win.aug_reroll_busy is True
    for _ in range(500):
        if not win.aug_reroll_results.empty():
            break
        time.sleep(0.01)
    assert not win.aug_reroll_results.empty()
    QtApp.exit_augment_view(win)
    assert session["frozen"] is True
    QtApp.drain_aug_reroll_scan(win)
    assert win.aug_reroll_busy is False
    assert session["choices"] == original
    assert not any(event == "augment.reroll_fast_scan" for event, _ in records)

    # Thread start failure must release the busy flag instead of wedging reroll forever.
    class _BrokenThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            raise RuntimeError("thread unavailable")

    session["exited"] = False
    session["frozen"] = False
    session["session_id"] = "sess-start-fail"
    monkeypatch.setattr(app_module.threading, "Thread", _BrokenThread)
    records.clear()
    QtApp._trigger_augment_reroll_fast_scan(win, 30.0, "sess-start-fail")
    assert win.aug_reroll_busy is False
    assert any(event == "augment.reroll_start_failed" and kw.get("error") == "RuntimeError"
               for event, kw in records)


def test_user_removed_nonempty_excludes_pillar_confirmation(monkeypatch):
    import time
    from types import SimpleNamespace
    from tft_assistant.qt_ui import app as app_module

    records = []
    monkeypatch.setattr(app_module.debug, "record", lambda event, **kw: records.append((event, kw)))
    choices = ["DA_A", "DA_B", "DA_C"]
    pending = {"choices": list(choices), "stage": "3-2", "closed_at": time.monotonic()}
    win = SimpleNamespace(
        session=object(), _pending_aug_pick=pending, _pillar_confirm_votes={},
        owned_augments=[], _user_removed_augments={"DA_B"},
        last_board_scan={"stage": "3-2"},
        state=SimpleNamespace(augments=[]), _last_auto_aug_round=None,
        _save_active_match_state=lambda: None, last_direction_sig=None,
        _augment_session_generation=0,
    )
    # Removed candidate is never voted/confirmed even if seen repeatedly.
    for _ in range(3):
        QtApp._sync_pillar_augments(win, ["DA_B"], object(), non_combat_evidence=True)
    assert win.owned_augments == []
    assert win._pillar_confirm_votes == {}
    checks = [kw for event, kw in records if event == "augment.confirm_check"]
    assert checks and checks[-1]["matches"] == []
    assert checks[-1]["candidates"] == sorted(choices)

    # A non-removed candidate still requires two consecutive votes and confirms correctly.
    QtApp._sync_pillar_augments(win, ["DA_A"], object(), non_combat_evidence=True)
    assert win.owned_augments == []
    assert win._pillar_confirm_votes == {"DA_A": 1}
    QtApp._sync_pillar_augments(win, ["DA_A"], object(), non_combat_evidence=True)
    assert win.owned_augments == ["DA_A"]
    assert "DA_B" not in win.owned_augments


def test_probe_start_failure_clears_votes_and_requires_fresh_two_votes(monkeypatch):
    import time
    from queue import SimpleQueue
    from types import SimpleNamespace
    from unittest.mock import Mock
    from PIL import Image
    from tft_assistant.qt_ui import app as app_module

    records = []
    monkeypatch.setattr(app_module.debug, "record", lambda event, **kw: records.append((event, kw)))
    monkeypatch.setattr(app_module.capture, "is_foreground", lambda w: True)
    pending = {"stage": "3-2", "choices": ["DA_A", "DA_B", "DA_C"], "closed_at": time.monotonic()}
    pillar = SimpleNamespace(ready=True, read=lambda *a, **k: {"augments": ["DA_A"], "slots": []})
    win = SimpleNamespace(
        window_picker=SimpleNamespace(currentIndex=lambda: 0),
        windows=[SimpleNamespace(standalone=True, handle=1)],
        board_scanner=SimpleNamespace(pillar=pillar),
        _pillar_busy=False, shop_scan_busy=False, _next_pillar_check=0.0,
        capture_generation=7, _pillar_results=SimpleQueue(),
        game_frames=SimpleNamespace(
            foreground_strip=lambda w, box: (Image.new("RGB", (640, 360), "grey"), (2560, 1440))),
        closed=False, session=SimpleNamespace(paused=False), _pending_aug_pick=pending,
        _active_aug_session=None, _pillar_confirm_votes={"DA_A": 1},
        owned_augments=[], _user_removed_augments=set(),
        _augment_session_generation=0, last_board_scan={"stage": "3-2"},
        state=SimpleNamespace(augments=[]), _last_auto_aug_round=None,
        _save_active_match_state=lambda: None, last_direction_sig=None,
        catalog=object(),
    )
    win._sync_pillar_augments = lambda *a, **k: QtApp._sync_pillar_augments(win, *a, **k)
    monkeypatch.setattr(app_module, "has_enemy_healthbars", lambda image: False)

    class _BrokenThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            raise RuntimeError("thread unavailable")

    # Probe startup failure must clear the prior first vote and release busy.
    monkeypatch.setattr(app_module.threading, "Thread", _BrokenThread)
    QtApp._probe_pillar(win, pending, 100.0)
    assert win._pillar_busy is False
    assert win._pillar_confirm_votes == {}
    assert any(event == "augment.probe_failed" and kw.get("error") == "RuntimeError"
               for event, kw in records)
    assert win._pillar_results.empty()

    # Successful probes after the failure start from zero: A becomes only vote #1, not #2.
    monkeypatch.setattr(app_module.threading, "Thread",
                        lambda target, **kw: SimpleNamespace(start=target))
    QtApp._probe_pillar(win, pending, 200.0)
    QtApp._drain_pillar_checks(win)
    assert win._pillar_confirm_votes == {"DA_A": 1}
    assert win.owned_augments == []

    # A second consecutive successful probe confirms only after truly fresh two votes.
    QtApp._probe_pillar(win, pending, 300.0)
    QtApp._drain_pillar_checks(win)
    assert win.owned_augments == ["DA_A"]
    assert win._pending_aug_pick is None


def test_scan_dispatched_before_clear_does_not_rebuild_active_or_pending(monkeypatch):
    from queue import Queue
    from types import SimpleNamespace
    from unittest.mock import Mock
    from PIL import Image
    from tft_assistant.data import DataStore
    from tft_assistant.qt_ui import app as app_module

    records = []
    monkeypatch.setattr(app_module.debug, "record", lambda event, **kw: records.append((event, kw)))
    catalog = DataStore().load()
    choices = list(catalog.entities["augments"].keys())[:3]
    win = _augment_view_scan_win(catalog, choices, _augment_session_generation=0,
                                 _augment_view_exited_stage=None, _augment_view_exit_version=0,
                                 _active_aug_session=None, _pending_aug_pick=None,
                                 _pillar_confirm_votes={})
    win.board_scan_busy = False
    win.capture_generation = 1
    win._set_busy_bar = lambda active: None
    win._should_scan_augments = lambda trigger: True
    scanner = Mock()
    scanner.scan.return_value = {"stage": "2-1", "augment_choices": list(choices), "elapsed_ms": 5}
    win._get_board_scanner = lambda cat: scanner
    win.board_scan_results = Queue()
    win.jev = None
    tasks = []
    monkeypatch.setattr(app_module.threading, "Thread",
                        lambda target, **kw: SimpleNamespace(start=lambda: tasks.append(target)))

    # Dispatch a card-containing full scan before the player clears owned augments.
    QtApp._start_board_scan(win, Image.new("RGB", (10, 10)), catalog, trigger="hotkey")
    assert win.board_scan_busy is True
    # Clear owned augments while the scan is in flight -> bumps _augment_session_generation.
    QtApp.clear_owned_augments(win)
    assert win._augment_session_generation == 1
    assert win._active_aug_session is None and win._pending_aug_pick is None

    tasks[0]()
    scan, returned_catalog, generation, restore, trigger, error = win.board_scan_results.get_nowait()
    assert error is None and scan["_augment_session_generation"] == 0
    exit_version = scan.pop("_augment_view_exit_version")
    session_generation = scan.pop("_augment_session_generation")

    # Late pre-clear scan with stale generation discards the augment part untouched.
    win.last_board_scan = {"stage": "2-1", "augment_choices": list(choices)}
    QtApp._apply_augment_scan(
        win, scan, catalog, restore, trigger, 5,
        exit_version=exit_version, session_generation=session_generation,
    )
    assert win._active_aug_session is None
    assert win._pending_aug_pick is None
    assert win._augment_view_exited_stage is None
    assert win._pillar_confirm_votes == {}
    assert "augment_choices" not in scan
    assert "augment_choices" not in win.last_board_scan
    assert win.owned_augments == []
    assert any(event == "augment.stale_scan_ignored" and kw.get("stale_generation") is True
               for event, kw in records)


def test_exited_old_stage_scan_late_does_not_clear_exit_marker(monkeypatch):
    from tft_assistant.qt_ui import app as app_module

    records = []
    monkeypatch.setattr(app_module.debug, "record", lambda event, **kw: records.append((event, kw)))
    choices = ["DA_A", "DA_B", "DA_C"]
    pending = {"choices": list(choices), "stage": "2-1", "closed_at": 100.0, "generation": 0}
    win = _augment_view_scan_win(object(), choices)
    win._pending_aug_pick = pending
    win._augment_view_exited_stage = "2-1"
    win._augment_view_exit_version = 1
    win._augment_session_generation = 0
    session = win._active_aug_session
    # Pre-exit scan of a different (old) stage returns late after the player exited view on 2-1.
    late_scan = {"stage": "3-3", "augment_choices": ["DA_X", "DA_Y", "DA_Z"], "elapsed_ms": 5}
    win.last_board_scan = {"stage": "3-3", "augment_choices": ["DA_X", "DA_Y", "DA_Z"]}
    QtApp._apply_augment_scan(
        win, late_scan, object(), False, "hotkey", 5,
        exit_version=0, session_generation=0,
    )
    assert win._augment_view_exited_stage == "2-1"
    assert win._augment_view_exit_version == 1
    assert win._active_aug_session is session and session.get("frozen") is True
    assert win._pending_aug_pick is pending
    assert win._pillar_confirm_votes == {}
    assert win._recent_modal_choices == set()
    assert win.last_augment_comparison == {"stale": True}
    assert "augment_choices" not in late_scan
    assert "augment_choices" not in win.last_board_scan
    assert any(event == "augment.stale_scan_ignored" and kw.get("stale_exit") is True
               for event, kw in records)


def _stale_drain_win(monkeypatch, *, exit_version, session_generation, stage="2-1"):
    import time
    from queue import Queue
    from types import SimpleNamespace
    from tft_assistant.qt_ui import app as app_module

    records = []
    monkeypatch.setattr(app_module.debug, "record", lambda event, **kw: records.append((event, kw)))
    choices = ["DA_A", "DA_B", "DA_C"]
    active = {
        "choices": list(choices), "stage": "2-1", "session_id": "sess-frozen",
        "exited": True, "frozen": True,
        "clicked_slot": 1, "clicked_ts": 10.0, "click_locked": True,
        "last_hover_slot": 1, "last_hover_ts": 10.0,
        "hover_slot": 1, "hover_started_ts": 9.0,
        "last_stable_slot": 1, "last_stable_ts": 10.0,
        "last_reroll_click_ts": 0.0,
    }
    pending = {"choices": list(choices), "stage": "2-1",
               "closed_at": time.monotonic(), "generation": session_generation}
    votes = {"DA_A": 1}
    state = SimpleNamespace(augments=[])

    def _must_not_run(name):
        def _boom(*args, **kwargs):
            raise AssertionError(f"{name} must not run for stale frame")
        return _boom

    win = SimpleNamespace(
        board_scan_results=Queue(), board_scan_busy=True, capture_generation=7, closed=False,
        _set_busy_bar=lambda active_bar: None, hotkey=None,
        drain_shop_scan=lambda: None, drain_aug_reroll_scan=lambda: None,
        _drain_pillar_checks=lambda: None, drain_comp_updates=lambda: None,
        drain_asset_sync=lambda: None, drain_release_check=lambda: None,
        update_overlay=lambda: None,
        _augment_view_exit_version=2, _augment_session_generation=5,
        _augment_view_exited_stage="2-1",
        _active_aug_session=active, _pending_aug_pick=pending,
        _pillar_confirm_votes=votes, owned_augments=[], unlocked_champions=set(),
        state=state, last_board_scan={"stage": stage},
        _should_skip_board_scan_frame=_must_not_run("_should_skip_board_scan_frame"),
        _update_match_progress_from_scan=_must_not_run("_update_match_progress_from_scan"),
        _resolve_pending_augment_choice=_must_not_run("_resolve_pending_augment_choice"),
        _finalize_board_scan=_must_not_run("_finalize_board_scan"),
        _apply_augment_scan=_must_not_run("_apply_augment_scan"),
    )
    win._apply_board_scan = lambda scan, catalog, restore, trigger: QtApp._apply_board_scan(
        win, scan, catalog, restore, trigger)
    return win, active, pending, votes, state, records


def test_drain_late_stage1_frame_from_stale_generation_changes_nothing(monkeypatch):
    from tft_assistant.qt_ui import app as app_module

    win, active, pending, votes, state, records = _stale_drain_win(
        monkeypatch, exit_version=2, session_generation=4, stage="2-1",
    )
    late_stage1 = {
        "stage": "1-2", "level": 2, "gold": 0, "traits": [], "equipped_items": [],
        "inventory_items": [], "inventory_components": {}, "recap_units": [],
        "shop_units": [None] * 5, "elapsed_ms": 10,
        "_augment_view_exit_version": 2, "_augment_session_generation": 4,
    }
    win.board_scan_results.put((late_stage1, object(), 7, False, "hotkey", None))
    QtApp.drain(win)
    assert win.board_scan_busy is False
    assert win._augment_view_exited_stage == "2-1"
    assert win._augment_view_exit_version == 2
    assert win._augment_session_generation == 5
    assert win._active_aug_session is active and active["frozen"] is True
    assert win._pending_aug_pick is pending
    assert win._pillar_confirm_votes is votes and votes == {"DA_A": 1}
    assert win.owned_augments == [] and win.unlocked_champions == set()
    assert win.last_board_scan == {"stage": "2-1"}
    assert state.augments == []
    assert any(event == "augment.stale_scan_ignored" and kw.get("source") == "frame"
               and kw.get("stale_generation") is True and kw.get("stale_exit") is False
               for event, kw in records)


def test_drain_late_cardless_frame_from_stale_exit_version_changes_nothing(monkeypatch):
    from tft_assistant.qt_ui import app as app_module

    win, active, pending, votes, state, records = _stale_drain_win(
        monkeypatch, exit_version=1, session_generation=5, stage="2-1",
    )
    late_cardless = {
        "stage": "2-1", "level": 5, "gold": 40, "traits": [], "equipped_items": [],
        "inventory_items": [], "inventory_components": {}, "recap_units": [],
        "shop_units": [None] * 5, "pillar_augments": ["DA_B"], "elapsed_ms": 10,
        "_augment_view_exit_version": 1, "_augment_session_generation": 5,
    }
    win.board_scan_results.put((late_cardless, object(), 7, False, "hotkey", None))
    QtApp.drain(win)
    assert win.board_scan_busy is False
    assert win._augment_view_exited_stage == "2-1"
    assert win._augment_view_exit_version == 2
    assert win._augment_session_generation == 5
    assert win._active_aug_session is active and active["frozen"] is True
    assert win._pending_aug_pick is pending
    assert win._pillar_confirm_votes is votes and votes == {"DA_A": 1}
    assert win.owned_augments == []
    assert win.last_board_scan == {"stage": "2-1"}
    assert state.augments == []
    assert any(event == "augment.stale_scan_ignored" and kw.get("source") == "frame"
               and kw.get("stale_exit") is True and kw.get("stale_generation") is False
               for event, kw in records)
