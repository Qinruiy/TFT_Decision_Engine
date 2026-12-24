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
    win = Mock(session=object(), _pending_aug_pick=None, _pillar_confirm_votes={},
               owned_augments=['DA_GiantAndMighty'], _user_removed_augments=set(),
               last_board_scan={'stage': '4-2'})
    def sync(*picks):
        QtApp._sync_pillar_augments(win, list(picks), object())
    for _ in range(4):
        sync('DA_19_JazzCirclet', 'DA_19_JazzCrown')
    assert win.owned_augments == ['DA_GiantAndMighty']
    win._pending_aug_pick = {'stage':'4-2','choices':['DA_CommerceCore','DA_DangerousDuetIII']}
    sync('DA_CommerceCore', 'DA_DangerousDuetIII')
    sync('DA_CommerceCore')
    sync()
    sync('DA_CommerceCore')
    assert len(win.owned_augments) == 1
    sync('DA_CommerceCore', 'DA_19_JazzCrown')
    assert win.owned_augments == ['DA_GiantAndMighty','DA_CommerceCore']
    assert win._pending_aug_pick is None


def test_pillar_probe_rejects_stale_and_requires_two_frames(monkeypatch):
    from queue import SimpleQueue
    from tft_assistant.qt_ui import app
    monkeypatch.setattr(app.capture, 'is_foreground', lambda w: True)
    pending = dict(stage='3-2', choices=['A', 'B', 'C'])
    win = Mock(_pillar_results=SimpleQueue(), _pillar_confirm_votes={}, _pending_aug_pick=pending,
               session=SimpleNamespace(paused=False), capture_generation=7, closed=False,
               _active_aug_session=None, owned_augments=[], _user_removed_augments=set(),
               last_board_scan={'stage': '3-2'})
    win._sync_pillar_augments = lambda *a, **k: QtApp._sync_pillar_augments(win, *a, **k)
    def drain(gen, session):
        win._pillar_results.put((gen, session, object(), {'augments': ['B'], 'slots': []}))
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
    QtApp._sync_pillar_augments(win, ["DA_HeartOfSteel"], object())
    assert win.owned_augments == []
    assert win._pillar_confirm_votes == {"DA_HeartOfSteel": 1}
    QtApp._sync_pillar_augments(win, ["DA_HeartOfSteel"], object())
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
    QtApp._sync_pillar_augments(win, [], object(), probe_slots=[])
    assert win.owned_augments == []
    assert win._pending_aug_pick is pending
    assert any(event == "augment.confirm_check" and kw.get("matches") == [] for event, kw in records)

    # Next prep (3-3) exposes the already-picked icon on the pedestal; two votes confirm it.
    QtApp._sync_pillar_augments(win, ["DA_MoneyHungryPlus"], object())
    assert win.owned_augments == []
    QtApp._sync_pillar_augments(win, ["DA_MoneyHungryPlus"], object())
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
        QtApp._sync_pillar_augments(expired, ["DA_B"], object())
    assert expired.owned_augments == []
    assert expired._pending_aug_pick is not None

    # Combat remains off-limits even on own-board wait (avoids opponent pedestal confusion).
    combat = make_win(67.0)
    for _ in range(3):
        QtApp._sync_pillar_augments(combat, ["DA_B"], object(), in_combat=True)
    assert combat.owned_augments == []
    assert combat._pillar_confirm_votes == {}

    # Multiple distinct candidates matched at once never confirm.
    ambiguous = make_win(5.0)
    for _ in range(3):
        QtApp._sync_pillar_augments(ambiguous, ["DA_B", "DA_C"], object())
    assert ambiguous.owned_augments == []
    assert ambiguous._pillar_confirm_votes == {}

    # Already owned / user-removed candidates are excluded from offered_matches.
    owned = make_win(5.0, owned=["DA_B"])
    for _ in range(3):
        QtApp._sync_pillar_augments(owned, ["DA_B"], object())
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
