import json
from types import SimpleNamespace
from unittest.mock import Mock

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


def probe_body():
    cat = DataStore().load()
    body, _ = jev.plan({'stage': '4-2', 'gold': 42, 'level': 8},
                       {'mode': 'locked'}, cat, [], 'placement', None)
    return body


def turn(ai, cat, now, stage='4-2', **kw):
    return ai.advise(dict(stage=stage, gold=42, level=8, **kw), {'mode': 'locked'},
                     cat, [], 'placement', None, now=now)


def _proxy_config(monkeypatch, tmp_path, env_proxy, file_text):
    monkeypatch.setattr(jev, 'DATA', tmp_path)
    if file_text is not None:
        (tmp_path / 'config').mkdir(exist_ok=True)
        (tmp_path / 'config/jev-proxy.txt').write_text(file_text, encoding='utf-8-sig')
    if env_proxy is None:
        monkeypatch.delenv('TYPESAFE_API_PROXY', raising=False)
    else:
        monkeypatch.setenv('TYPESAFE_API_PROXY', env_proxy)


def _request_direction(monkeypatch):
    from unittest.mock import Mock
    monkeypatch.setenv('TYPESAFE_API_KEY', 'test')
    conn = Mock()
    conn.source_address = None
    conn.timeout = 4
    response = Mock(status=200)
    response.read.return_value = b'{}'
    conn.getresponse.return_value = response
    factory = Mock(return_value=conn)

    def make_conn(*args, **kwargs):
        if len(args) >= 2:
            conn.host, conn.port = args[0], args[1]
            conn.timeout = kwargs.get('timeout', conn.timeout)
        return conn

    factory.side_effect = make_conn
    monkeypatch.setattr(jev.http.client, 'HTTPSConnection', factory)
    return factory


def _assert_direct(factory, conn):
    factory.assert_called_once_with('api.typesafe.ai', timeout=4)
    conn.set_tunnel.assert_not_called()
    conn.connect.assert_not_called()
    conn.request.assert_called_once()
    assert conn._jev_uses_proxy is False


def _assert_proxy(factory, conn, host, port):
    factory.assert_called_once_with(host, port, timeout=4)
    conn.set_tunnel.assert_called_once_with('api.typesafe.ai', 443)
    conn._create_connection.assert_called_once_with((host, port), 4, None)
    conn._tunnel.assert_called_once()
    conn._context.wrap_socket.assert_called_once()
    conn.request.assert_called_once()
    assert conn._jev_uses_proxy is True


@pytest.mark.parametrize('env_proxy', [None, '', '   \t ', 'http://env-proxy:8080'])
def test_request_connection_direction_and_blank_env_falls_back_to_file(monkeypatch, tmp_path, env_proxy):
    _proxy_config(monkeypatch, tmp_path, env_proxy, 'http://file-proxy:7890\n')
    factory = _request_direction(monkeypatch)
    jev.request(probe_body())
    expected = ('env-proxy', 8080) if env_proxy == 'http://env-proxy:8080' else ('file-proxy', 7890)
    _assert_proxy(factory, factory.return_value, *expected)


def test_request_explicit_direct_from_env_or_file(monkeypatch, tmp_path):
    for env_proxy, file_text in (('direct', None), (None, 'direct\n'), ('  DiReCt  ', None)):
        _proxy_config(monkeypatch, tmp_path, env_proxy, file_text)
        factory = _request_direction(monkeypatch)
        jev.request(probe_body())
        _assert_direct(factory, factory.return_value)


@pytest.mark.parametrize('env_proxy, file_text', [
    (None, None),                 # no env, no file -> fail closed
    (None, ''),                   # empty config file
    (None, '  \n\t'),             # whitespace config file
    ('', '   \n'),                # blank env + blank file
    ('socks5://localhost:1080', 'http://localhost:7890'),  # invalid env does not fall back
    (None, 'socks5://localhost:1080'),                      # invalid file
    (None, 'http://user@localhost:7890'),
    ('http://localhost:99999', None),                        # out-of-range port
    ('http://localhost:0', None),                            # zero port
    ('http://localhost:abc', None),                          # non-numeric port
    ('http://[::1', None),                                   # malformed IPv6 brackets
    ('http://localhost:7890/extra', None),                   # path not allowed
    ('https://localhost:7890', None),                        # only http CONNECT proxy
    ('http://localhost:', None),                             # explicit empty port
    ('http://proxy:\r:7890', None),                          # internal CR control char
    ('http://pro\nxy:7890', None),                           # internal LF control char
    (None, 'http://proxy:\x00:7890'),                        # NUL control char in file
    (None, 'http://localhost:\n'),                           # empty port in file
])
def test_missing_empty_or_invalid_proxy_fails_closed(monkeypatch, tmp_path, env_proxy, file_text):
    _proxy_config(monkeypatch, tmp_path, env_proxy, file_text)
    factory = _request_direction(monkeypatch)
    with pytest.raises(jev.JevProxyConfigError):
        jev.request(probe_body())
    factory.assert_not_called()


def test_invalid_encoding_proxy_config_is_config_error(monkeypatch, tmp_path):
    monkeypatch.setattr(jev, 'DATA', tmp_path)
    (tmp_path / 'config').mkdir()
    (tmp_path / 'config/jev-proxy.txt').write_bytes(b'\xff\xfe\x80invalid-utf8')
    monkeypatch.delenv('TYPESAFE_API_PROXY', raising=False)
    factory = _request_direction(monkeypatch)
    with pytest.raises(jev.JevProxyConfigError):
        jev.request(probe_body())
    factory.assert_not_called()


def test_failed_proxy_never_retries_direct(monkeypatch, tmp_path):
    _proxy_config(monkeypatch, tmp_path, 'http://localhost:7890', None)
    factory = _request_direction(monkeypatch)
    conn = factory.return_value
    conn._tunnel.side_effect = OSError('Tunnel connection failed: 403 Forbidden')
    with pytest.raises(jev.JevProxyConnectionError) as exc_info:
        jev.request(probe_body())
    assert isinstance(exc_info.value, OSError)
    factory.assert_called_once_with('localhost', 7890, timeout=4)
    conn.set_tunnel.assert_called_once_with('api.typesafe.ai', 443)
    conn._create_connection.assert_called_once_with(('localhost', 7890), 4, None)
    conn._context.wrap_socket.assert_not_called()
    conn.request.assert_not_called()
    conn.close.assert_called_once()


def test_post_tunnel_timeout_is_network_not_proxy_error(monkeypatch, tmp_path):
    _proxy_config(monkeypatch, tmp_path, 'http://localhost:7890', None)
    factory = _request_direction(monkeypatch)
    conn = factory.return_value
    conn.getresponse.side_effect = TimeoutError('read timed out')
    with pytest.raises(TimeoutError) as exc_info:
        jev.request(probe_body())
    assert not isinstance(exc_info.value, jev.JevProxyConnectionError)
    conn._tunnel.assert_called_once()
    conn._context.wrap_socket.assert_called_once()
    conn.request.assert_called_once()
    conn.close.assert_called_once()


def test_target_tls_handshake_timeout_is_network_not_proxy_error(monkeypatch, tmp_path):
    _proxy_config(monkeypatch, tmp_path, 'http://localhost:7890', None)
    factory = _request_direction(monkeypatch)
    conn = factory.return_value
    conn._context.wrap_socket.side_effect = TimeoutError('target TLS handshake timed out')
    with pytest.raises(TimeoutError) as exc_info:
        jev.request(probe_body())
    assert not isinstance(exc_info.value, jev.JevProxyConnectionError)
    conn._create_connection.assert_called_once()
    conn._tunnel.assert_called_once()
    conn._context.wrap_socket.assert_called_once()
    conn.request.assert_not_called()
    conn.close.assert_called_once()


def test_proxy_rejection_is_distinct_from_server_rejection(monkeypatch):
    def proxy_refused(body):
        raise jev.JevProxyConnectionError('proxy refused CONNECT')

    def server_refused(body):
        raise ConnectionError(451)

    proxy_ai = jev.Advisor(proxy_refused)
    token = (proxy_ai.match, ('locked', '4-2'), 0.0)
    proxy_ai._run(token, {}, {})
    _, _, proxy_status, _, _ = proxy_ai.results.get_nowait()
    assert proxy_status == 'proxy_error'

    server_ai = jev.Advisor(server_refused)
    token = (server_ai.match, ('locked', '4-2'), 0.0)
    server_ai._run(token, {}, {})
    _, _, server_status, _, _ = server_ai.results.get_nowait()
    assert server_status == 'http_451'


@pytest.mark.parametrize('env_proxy, file_text, raw_bytes', [
    (None, '\n', None),
    ('http://localhost:99999', None, None),
    ('http://[::1', None, None),
    ('http://proxy:', None, None),
    ('http://pro\nxy:7890', None, None),
    (None, None, b'\xff\xfe\x80invalid-utf8'),
])
def test_proxy_config_error_stops_session_and_alerts(catalog, monkeypatch, tmp_path, env_proxy, file_text, raw_bytes):
    _proxy_config(monkeypatch, tmp_path, env_proxy, file_text)
    if raw_bytes is not None:
        (tmp_path / 'config').mkdir(exist_ok=True)
        (tmp_path / 'config/jev-proxy.txt').write_bytes(raw_bytes)
        monkeypatch.delenv('TYPESAFE_API_PROXY', raising=False)
    monkeypatch.setenv('TYPESAFE_API_KEY', 'test')
    calls = []
    factory = _request_direction(monkeypatch)
    ai = jev.Advisor(jev.request)
    assert not turn(ai, catalog, 0)
    assert not turn(ai, catalog, 1)
    assert ai.blocked is True
    assert '代理' in ai.notice
    assert ai.backoff == 2  # only dispatch cooldown; no 45s network backoff
    assert ai.used == 1
    assert not turn(ai, catalog, 60, '5-1')
    assert ai.used == 1
    factory.assert_not_called()


@pytest.mark.parametrize('code', [401, 403, 451])
def test_proxied_http_rejection_blocks_same_session_and_still_alerts(catalog, monkeypatch, tmp_path, code):
    _proxy_config(monkeypatch, tmp_path, 'http://localhost:7890', None)
    monkeypatch.setenv('TYPESAFE_API_KEY', 'test')
    factory = Mock()
    conn = factory.return_value
    response = Mock(status=code)
    response.read.return_value = b'{}'
    conn.getresponse.return_value = response
    monkeypatch.setattr(jev.http.client, 'HTTPSConnection', factory)
    records = []
    monkeypatch.setattr(jev.debug, 'record', lambda event, **kw: records.append((event, kw)))
    ai = jev.Advisor(jev.request)
    assert not turn(ai, catalog, 0)
    assert not turn(ai, catalog, 1)
    assert ai.blocked is True
    assert ai.notice
    assert ai.used == 1
    assert any(event == 'jev.result' and kw.get('status') == f'http_{code}'
               for event, kw in records)
    assert not turn(ai, catalog, 60, '5-1')
    assert factory.call_count == 1


@pytest.mark.parametrize('code', [401, 403, 451])
def test_proxied_rejection_after_reset_logs_and_blocks_late_response(catalog, monkeypatch, tmp_path, code):
    _proxy_config(monkeypatch, tmp_path, 'http://localhost:7890', None)
    monkeypatch.setenv('TYPESAFE_API_KEY', 'test')
    factory = Mock()
    conn = factory.return_value
    response = Mock(status=code)
    response.read.return_value = b'{}'
    conn.getresponse.return_value = response
    monkeypatch.setattr(jev.http.client, 'HTTPSConnection', factory)
    records = []
    monkeypatch.setattr(jev.debug, 'record', lambda event, **kw: records.append((event, kw)))
    ai = jev.Advisor(jev.request)
    assert not turn(ai, catalog, 0)
    ai.reset()
    records.clear()
    assert not turn(ai, catalog, 60, '5-1')
    assert ai.blocked is True
    assert ai.notice
    assert any(event == 'jev.result' and kw.get('status') == f'http_{code}' and kw.get('stale') is True
               for event, kw in records)
    assert not turn(ai, catalog, 120, '5-2')
    assert factory.call_count == 1


def test_proxy_refusal_backs_off_without_permanent_block(catalog, monkeypatch, tmp_path):
    _proxy_config(monkeypatch, tmp_path, 'http://localhost:7890', None)
    monkeypatch.setenv('TYPESAFE_API_KEY', 'test')
    factory = Mock()
    conn = factory.return_value
    conn._tunnel.side_effect = OSError('CONNECT refused')
    response = Mock(status=200)
    response.read.return_value = b'{}'
    conn.getresponse.return_value = response
    monkeypatch.setattr(jev.http.client, 'HTTPSConnection', factory)
    ai = jev.Advisor(jev.request)
    assert not turn(ai, catalog, 0)
    assert not turn(ai, catalog, 1)
    assert ai.blocked is False
    assert '代理' in ai.notice
    assert ai.backoff == 46
    assert ai.used == 1
    factory.assert_called_once()
    # After the 45s backoff, another request is allowed and the proxy is retried.
    conn._tunnel.side_effect = None
    assert not turn(ai, catalog, 50, '5-1')
    assert ai.used == 2
    assert factory.call_count == 2
    assert ai.blocked is False


@pytest.mark.parametrize('code', [401, 403, 451])
def test_auth_or_region_rejection_after_reset_still_blocks_late_response(catalog, code):
    calls = []

    def fail(body):
        calls.append(body)
        raise ConnectionError(code)

    ai = jev.Advisor(fail)
    assert not turn(ai, catalog, 0)
    assert calls
    ai.reset()
    # The first response was queued after dispatch; reset changes self.match before it is drained.
    assert not turn(ai, catalog, 60, '5-1')
    assert ai.blocked is True
    assert ai.notice
    assert not turn(ai, catalog, 120, '5-2')
    assert len(calls) == 1


def test_default_off(monkeypatch):
    monkeypatch.delenv('TDE_JEV', raising=False)
    assert jev.Advisor.configured() is None
    monkeypatch.setenv('TDE_JEV', '1')
    monkeypatch.delenv('TYPESAFE_API_KEY', raising=False)
    assert jev.Advisor.configured() is None
    monkeypatch.setenv('TYPESAFE_API_KEY', 'test')
    assert jev.Advisor.configured() is not None


def test_plan_goal_is_single_allowlisted_field(catalog):
    scan = dict(stage='4-2', gold=42, level=8)
    for goal, expected in (('placement', '優先穩定進前四'), ('win', '優先爭取第一名'), ('top4', '優先爭取前四名')):
        body, _ = jev.plan(scan, {'mode': 'locked'}, catalog, [], goal, None)
        assert body['state']['goal'] == expected
    assert jev.plan(scan, {'mode': 'locked'}, catalog, [], 'invalid', None) is None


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


def test_advise_identity_and_budget_split_preserves_scheduling(catalog):
    calls = []
    ai = jev.Advisor(lambda body: calls.append(body) or answer())
    scan = dict(stage='4-2', gold=42, level=8, roster_ids=['DA_19_Ahri'], inventory_items=['DA_InfinityEdge'])
    assert not ai.advise(scan, {'mode': 'locked'}, catalog, [], 'placement', None, now=0)
    assert ai.used == 1 and len(calls) == 1
    # Same snapshot + same identity never re-sends.
    assert not ai.advise(dict(scan), {'mode': 'locked'}, catalog, [], 'placement', None, now=60)
    assert ai.used == 1
    # A new roster/equipped identity after the cooldown is allowed.
    changed = dict(scan, roster_ids=['DA_19_Ahri', 'DA_Garen19'])
    assert not ai.advise(changed, {'mode': 'locked'}, catalog, [], 'placement', None, now=100)
    assert ai.used == 2
    # Per-stage budget caps stage 2 non-augment requests at 6.
    ai.used = 6
    ai.next_call = 0
    ai.sent.clear()
    assert not ai.advise(dict(stage='2-5', gold=50, level=6), {'mode': 'locked'}, catalog, [], 'placement', None, now=200)
    assert ai.used == 6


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
