import json
from types import SimpleNamespace

import pytest
from PIL import Image

from tft_assistant import jev
from tft_assistant.data import DataStore
from tft_assistant.overlay_model import build_overlay_payload


@pytest.fixture
def catalog(monkeypatch):
    monkeypatch.setenv('TDE_TW', '1')
    monkeypatch.delenv('TDE_JEV_VISION', raising=False)
    monkeypatch.setattr(jev.debug, 'record', lambda *a, **kw: None)
    monkeypatch.setattr(jev, 'threading', SimpleNamespace(Thread=lambda target, args, **kw:
                        SimpleNamespace(start=lambda: target(*args))))
    return DataStore().load()


def answer(key='tempo', pick='c0', confidence=.9):
    return {'answers': {key: {'type': 'choice', 'choice': pick, 'confidence': confidence}}}


def turn(ai, cat, now, stage='4-2', **kw):
    return ai.advise(dict(stage=stage, gold=42, level=8, **kw), {'mode': 'locked'},
                     cat, [], 'placement', None, now=now)


def test_proxy_file_and_override(monkeypatch, tmp_path):
    monkeypatch.setattr(jev, 'DATA', tmp_path)
    monkeypatch.delenv('TYPESAFE_API_PROXY', raising=False)
    assert jev._connection().host == 'api.typesafe.ai'
    (tmp_path / 'config').mkdir()
    (tmp_path / 'config/jev-proxy.txt').write_text('http://localhost:7890\n', encoding='utf-8-sig')
    conn = jev._connection()
    assert (conn.host, conn.port) == ('localhost', 7890)
    assert (conn._tunnel_host, conn._tunnel_port) == ('api.typesafe.ai', 443)
    monkeypatch.setenv('TYPESAFE_API_PROXY', 'localhost:8080')
    assert jev._connection().port == 8080
    monkeypatch.setenv('TYPESAFE_API_PROXY', 'direct')
    assert jev._connection().host == 'api.typesafe.ai'
    monkeypatch.setenv('TYPESAFE_API_PROXY', 'socks5://localhost:1080')
    with pytest.raises(ValueError):
        jev._connection()


def test_failed_proxy_never_retries_direct(monkeypatch):
    from unittest.mock import Mock
    monkeypatch.setenv('TYPESAFE_API_KEY', 'test')
    monkeypatch.setenv('TYPESAFE_API_PROXY', 'http://localhost:7890')
    factory = Mock()
    factory.return_value.request.side_effect = OSError('tunnel failed')
    monkeypatch.setattr(jev.http.client, 'HTTPSConnection', factory)
    with pytest.raises(OSError):
        jev.request({})
    factory.assert_called_once_with('localhost', 7890, timeout=4)
    factory.return_value.set_tunnel.assert_called_once_with('api.typesafe.ai', 443)
    factory.return_value.close.assert_called_once()


def test_default_off(monkeypatch):
    monkeypatch.delenv('TDE_JEV', raising=False)
    assert jev.Advisor.configured() is None
    monkeypatch.setenv('TDE_JEV', '1')
    monkeypatch.delenv('TYPESAFE_API_KEY', raising=False)
    assert jev.Advisor.configured() is None
    monkeypatch.setenv('TYPESAFE_API_KEY', 'test')
    assert jev.Advisor.configured() is not None


def test_verified_hud_and_roster(catalog):
    from tft_assistant.board_directions import BoardScanStabilizer
    tracker = BoardScanStabilizer(roster_ttl=150)
    uid = next(iter(catalog.entities['champions']))
    hud = {'level_alt': {'text': '級810/68', 'score': .98}}
    base = dict(level=8, stage='4-2', gold=44, hud_raw=hud)
    tracker.stabilize(dict(base, recap_units=[dict(id=uid, stars=2, stars_known=True)]), now_ts=0)
    cached = tracker.stabilize(dict(base, recap_units=[dict(id=uid, stars=3, stars_known=True)],
                                    recap_side='opponent'), now_ts=24)
    body, _ = jev.plan(cached, {'mode': 'locked'}, catalog, [], 'placement', {'units': [uid]})
    state = body['state']
    assert state['xp_to_next_level'] == 58
    assert state['last_known_stars'] == {catalog.display_name(uid): 2}
    assert state['target_overlap'] == [catalog.display_name(uid)]
    assert not jev.roster_stars(tracker.stabilize(base, now_ts=151))
    for text, score in [('級710/68', .99), ('級868/68', .98), ('級810/68', .61), ('1', .99)]:
        assert jev.experience(dict(level=8, hud_raw={'level_alt': dict(text=text, score=score)})) is None


def test_decision_inputs_and_local_candidates(catalog):
    c = catalog
    team = next(x for x in c.pack['comps'] if len(x['units']) >= 5)
    components = {k: 2 for k in c.entities['items'] if 'Component_' in k}
    scan = dict(stage='4-2', level=8, gold=42, inventory_components=components, chat='SECRET',
                shop_raw=['SECRET'], match='SECRET', image='SECRET')
    for target, question in ((None, 'team'), (team, 'craft')):
        p = build_overlay_payload(scan, c, target_comp=target and target['id'])
        body, labels = jev.plan(scan, p, c, [], 'placement', target)
        assert {'tempo', question} == set(labels)
        assert 'SECRET' not in json.dumps(body) and 'assets' not in body
        assert jev.render(answer(question), labels) == labels[question]['c0']
        for bad in (answer(question, 'unknown'), answer(question, 'invented'), answer(question, 'c0', .1)):
            assert not jev.render(bad, labels)


def test_augments_override_normal_cooldown(catalog):
    calls = []
    ai = jev.Advisor(lambda body: calls.append(body) or answer('augment'))
    turn(ai, catalog, 0)
    ids = list(catalog.entities['augments'])[:4]
    scan = dict(stage='4-2')
    def offer(t, opts):
        return ai.advise(scan, dict(mode='augments', items=[dict(id=x) for x in opts]),
                         catalog, [], 'win', None, now=t)
    assert not offer(3, ids[:2]) and len(calls) == 1
    assert not offer(4, ids[:3]) and len(calls) == 2
    assert catalog.display_name(ids[0]) in offer(5, ids[:3])
    assert not offer(6, ids[1:]) and len(calls) == 3


def test_level_cost_and_stale_balance(catalog):
    hud = {'level_alt': {'text': '級864/68', 'score': .99}}
    scan = dict(stage='5-1', level=8, gold=58, hud_raw=hud)
    payload = {'mode': 'locked'}
    ai = jev.Advisor(lambda body: answer('tempo', 'c1'))
    def advise(now):
        return ai.advise(scan, payload, catalog, [], 'placement', None, now=now)
    assert not advise(0)
    assert '剩 54 金' in advise(1)
    scan['gold'] = 56
    assert not advise(2)
    assert '剩 48 金' in jev.tempo_options(dict(level=8, gold=56, xp_to_next_level=5))[1][0]
    assert not any('升至' in name for name, _ in jev.tempo_options(dict(level=8, gold=7, xp_to_next_level=5)))


def test_milestones_and_advice_audit(catalog):
    ai = jev.Advisor(lambda body: answer())
    for now, stage in enumerate(('4-1', '4-2', '4-3', '4-5', '4-6')):
        turn(ai, catalog, now * 60, stage)
    assert ai.used == 3
    row = answer()
    details = {}
    labels = {'tempo': {'c0': '保留金錢', 'c1': '刷新商店'}}
    row['answers']['tempo']['probabilities'] = {'c0': .94, 'c1': .03, 'unknown': .03}
    assert jev.render(row, labels, details) == details['tempo']['recommendation']
    row['answers']['tempo']['choice'] = 'c1'
    assert not jev.render(row, labels, details)
    assert details['tempo']['reason'] == 'invalid'


def test_reference_does_not_override_unknown_or_vision():
    labels = {'tempo': {'c0': '保留金錢', 'c1': '買經驗值', 'c2': '刷新商店'}}
    result = answer('tempo', 'c2', .33)
    row = result['answers']['tempo']
    row['probabilities'] = {'c0': .09, 'c1': .07, 'c2': .50, 'unknown': .34}
    details = {}
    assert jev.render(result, labels, details) == '參考：刷新商店'
    assert details['tempo']['reason'] == 'reference'
    assert not jev.render({'answers': {'shop': row}}, {'shop': labels['tempo']})
    row['probabilities'].update(c0=.04, unknown=.39)
    assert not jev.render(result, labels)
    row.update(choice='unknown', confidence=.95)
    assert not jev.render(result, labels, details)
    assert details['tempo']['reason'] == 'unknown'


def test_augments_ignore_hud_drift_and_reserve_late_calls(catalog):
    ai = jev.Advisor(lambda body: answer('augment'))
    ids = list(catalog.entities['augments'])[:6]
    def offer(stage, now, options):
        return ai.advise(dict(stage=stage, gold=now), dict(mode='augments', items=[dict(id=x) for x in options]),
                         catalog, [], 'win', None, now=now)
    offer('3-2', 1, ids[:3])
    assert offer('3-2', 4, ids[:3][::-1]) and ai.used == 1
    for i in range(1, 4):
        offer('3-2', 5 + i*3, ids[i:i+3])
    assert ai.used == 3
    ai.used = 16
    turn(ai, catalog, 60)
    assert ai.used == 16
    turn(ai, catalog, 61, '5-1')
    assert ai.used == 17


def test_shop_refresh_dedupe_and_expiry(catalog):
    ai = jev.Advisor(lambda body: answer())
    assert not turn(ai, catalog, 0)
    assert turn(ai, catalog, 1, shop_units=['X']) == '保留金錢'
    assert not turn(ai, catalog, 27)
    assert not turn(ai, catalog, 50, shop_units=['Y']) and ai.used == 1
    turn(ai, catalog, 55, '4-3')
    assert ai.used == 1
    turn(ai, catalog, 60, '5-1')
    assert ai.used == 2 and not turn(ai, catalog, 61, '5-2')
    ai.reset()
    turn(ai, catalog, 60)
    ai.reset()
    assert not turn(ai, catalog, 61)
    assert not turn(ai, catalog, 70)


@pytest.mark.parametrize('error, blocked', [(ConnectionError(451), True), (TimeoutError(), False)])
def test_backoff_and_region(catalog, error, blocked):
    def fail(body):
        raise error
    ai = jev.Advisor(fail)
    turn(ai, catalog, 0)
    assert not turn(ai, catalog, 1)
    assert ai.blocked is blocked
    turn(ai, catalog, 42, '4-3')
    assert ai.used == 1
    turn(ai, catalog, 49, '5-1')
    assert ai.used == (1 if blocked else 2)


def test_vision_only_window_crop_and_repeated_miss(catalog):
    im = Image.new('RGB', (3840, 2160))
    scan = dict(shop_units=['A', None, 'B', None, None], shop_raw=['A', '凱', 'B', '', ''])
    assert jev.shop_crop(im, scan) is None
    im.info['tde_window_capture'] = True
    crop = jev.shop_crop(im, scan)
    assert crop[1].height < 75 and crop[1].width < 600
    calls = []
    ai = jev.Advisor(lambda body: calls.append(body) or answer('shop', 'u0'))
    ai.observe(scan, crop)
    ai.observe(scan, crop)
    assert ai.review is None
    ai.vision = True
    ai.observe(scan, crop)
    assert ai.review is None
    ai.observe(scan, crop)
    turn(ai, catalog, 1, **scan)
    assert len(calls[0]['assets']) == 1
    assert '推測第 2 格' in turn(ai, catalog, 2, **scan)
    assert not turn(ai, catalog, 3, shop_units=['x'] * 5)
