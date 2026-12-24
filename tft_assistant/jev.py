"""Opt-in TW advice. Only locally defined choices can reach the overlay."""
import base64
import functools
import hashlib
import http.client
import io
import json
import math
import os
import queue
import re
import secrets
import socket
import threading
import time

from urllib.parse import urlsplit

from . import diagnostics as debug
from .data import DATA
from .match_memory import ABANDON_REASONS


JEV_STATE_ALLOWLIST = frozenset({
    'game', 'season', 'stage', 'goal', 'level', 'gold', 'last_combat_roster',
    'roster_cached', 'traits', 'equipped', 'inventory', 'augments',
    'last_known_stars', 'xp_to_next_level', 'locked_team', 'core_builds',
    'target_overlap', 'local_plan', 'label', 'match_memory',
})
JEV_MEMORY_ALLOWLIST = frozenset({
    'generation', 'core_comp', 'augments', 'abandoned_comps', 'recent',
})
JEV_MEMORY_ABANDONED_ALLOWLIST = frozenset({'comp', 'reason'})
JEV_MEMORY_RECENT_ALLOWLIST = frozenset({'stage', 'hp', 'gold', 'level', 'streak', 'trend'})
JEV_MEMORY_MAX_CHARS = 480
JEV_PACE_VALUES = frozenset({'5级赌狗', '6级赌狗', '7级赌狗', '速8', '速9', '灵活运营', '常规运营'})
JEV_ROLE_VALUES = frozenset({'主C', '主坦', '核心', '副C', '副坦'})
JEV_ID_RE = re.compile(r'[A-Za-z0-9_.:-]{1,80}')
JEV_COMP_ID_RE = re.compile(r'(?:[0-9]{3,6}|academy:[a-zA-Z0-9_.-]{1,72})')
JEV_AUGMENT_ID_RE = re.compile(r'[A-Za-z0-9_.:-]{3,80}')
ADD_SUFFIX = ' 比較已知條件下的相對適配性，無法區分或都不適合才選 unknown。'
JEV_PROMPTS = {
    'augment': '比較三個增幅對本局目標的即時收益、核心裝備缺口及經濟代價。評級只作先驗，避免重複已有增幅的效益。' + ADD_SUFFIX,
    'team': '比較裝備、轉陣成本、羈絆與目標，優先考慮哪組核心？' + ADD_SUFFIX,
    'craft': '哪個合成選項最有利於目前的鎖定陣容？' + ADD_SUFFIX,
    'tempo': '選出本回合最符合陣容節奏的第一步。先對照目前階段與升級節點，再比較升級後餘額、核心星等及搜牌時機。未出現在統計中不代表缺少，勿假設血量或連敗。' + ADD_SUFFIX,
    'shop': '只依照 label 圖片辨識商店名稱，模糊或不符請選 unknown。 資料不足請選 unknown。',
}
UNKNOWN_CRITERIA = '選項不適用或沒有判斷依據'
SHOP_UNKNOWN_CRITERIA = '證據不足或沒有合適選項'
JEV_STAGE_RE = re.compile(r'[2-9]-[1-9]')
JEV_TREND_RE = re.compile(r'(?:flat|(?:hp|gold|lvl)[+-][0-9]{1,4}(?:,(?:hp|gold|lvl)[+-][0-9]{1,4}){0,2})')
_ASSET_LOCK = threading.Lock()
_PENDING_ASSET_AUTHS = {}
_PENDING_ASSET_ORDER = []
_PREPARED_ASSET_RECEIPTS = {}
_PREPARED_ASSET_ORDER = []
_ASSET_LIMIT = 64
_RECEIPT_LIMIT = 64
JEV_STATE_REQUIRED = frozenset({'game', 'season', 'stage', 'goal'})
JEV_MEMORY_MAX_ITEMS = 4
_REQUEST_GUARD = threading.local()
_LOCK_FACTORY = threading.Lock


class JevProxyConfigError(ValueError):
    """Raised when Jev has no usable proxy configuration; never falls back to direct."""


class JevProxyConnectionError(OSError):
    """Raised when the configured HTTP proxy refuses or fails the tunnel."""


class JevRequestCancelled(Exception):
    """Raised when a dispatched request became stale/paused before connecting."""


def _proxy_setting():
    """Return (setting, source): blank env falls back to the config file, then fails closed."""
    env = os.getenv('TYPESAFE_API_PROXY')
    if env is not None and env.strip():
        return env.strip(), 'env'
    try:
        text = (DATA / 'config/jev-proxy.txt').read_text(encoding='utf-8-sig')
    except FileNotFoundError:
        raise JevProxyConfigError(
            'TypeSafe proxy is not configured; set TYPESAFE_API_PROXY=direct to explicitly allow direct access'
        ) from None
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise JevProxyConfigError('Cannot read TypeSafe proxy config: ' + str(exc)) from exc
    value = text.strip()
    if not value:
        raise JevProxyConfigError('TypeSafe proxy config file is empty')
    return value, 'file'


def _proxy_endpoint(proxy):
    """Parse and validate the HTTP CONNECT proxy endpoint; every malformed value is a config error."""
    if not proxy or any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in proxy):
        raise JevProxyConfigError('Invalid TypeSafe HTTP proxy: control characters are not allowed')
    raw = proxy if '://' in proxy else 'http://' + proxy
    authority = raw.split('://', 1)[1].split('/', 1)[0].split('?', 1)[0].split('#', 1)[0]
    if authority.endswith(':'):
        raise JevProxyConfigError('Invalid TypeSafe HTTP proxy: empty port')
    try:
        url = urlsplit(raw)
        port = url.port
    except ValueError as exc:
        raise JevProxyConfigError('Invalid TypeSafe HTTP proxy: ' + str(exc)) from exc
    if (url.scheme != 'http' or not url.hostname or url.username is not None
            or url.path not in ('', '/') or url.query or url.fragment
            or port is not None and not 1 <= port <= 65535
            or any(ch.isspace() for ch in url.hostname.strip())):
        raise JevProxyConfigError('Invalid TypeSafe HTTP proxy')
    return url.hostname, port or 80


def _connection():
    proxy, _source = _proxy_setting()
    if proxy.lower() == 'direct':
        conn = http.client.HTTPSConnection('api.typesafe.ai', timeout=4)
        conn._jev_uses_proxy = False
        return conn
    host, port = _proxy_endpoint(proxy)
    conn = http.client.HTTPSConnection(host, port, timeout=4)
    conn._jev_uses_proxy = True
    conn.set_tunnel('api.typesafe.ai', 443)
    return conn


def _establish_tunnel(conn):
    """Connect to the proxy and complete only the HTTP CONNECT tunnel stage.

    Target TLS handshakes happen after `_tunnel()` returns and must not be classified as proxy errors.
    """
    try:
        conn.sock = conn._create_connection((conn.host, conn.port), conn.timeout, conn.source_address)
        try:
            conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError as exc:
            if getattr(exc, 'errno', None) != getattr(socket, 'ENOPROTOOPT', -1):
                raise
        conn._tunnel()
    except (OSError, http.client.HTTPException) as exc:
        raise JevProxyConnectionError('TypeSafe proxy CONNECT failed: ' + str(exc)) from exc


def _wrap_target_tls(conn):
    """TLS handshake with the target over the established tunnel; failures are ordinary network errors."""
    server_hostname = conn._tunnel_host or conn.host
    conn.sock = conn._context.wrap_socket(conn.sock, server_hostname=server_hostname)


def _is_json_primitive(value):
    return value is None or type(value) in (str, int, float, bool)


def _validate_json_tree(value, depth=0):
    if depth > 5:
        raise ValueError('Jev request body is too deeply nested')
    if _is_json_primitive(value):
        return
    if type(value) is dict:
        for key, item in value.items():
            if type(key) is not str:
                raise ValueError('Jev request body contains non-string keys')
            _validate_json_tree(item, depth + 1)
        return
    if type(value) is list:
        for item in value:
            _validate_json_tree(item, depth + 1)
        return
    raise ValueError('Jev request body contains unsupported value type')


@functools.lru_cache(maxsize=4)
def _build_trusted_vocab(pointer_mtime_ns, pointer_size, tw_mode):
    """Load (read-only) the local catalog vocabulary used for strict outbound checks."""
    from .data import DataStore
    cat = DataStore().load()
    vocab = {
        'season': getattr(cat, 'season', None),
        'champions': set(), 'items': set(), 'traits': set(), 'augments': set(),
        'champion_canonical': {}, 'item_canonical': {}, 'trait_canonical': {},
        'augment_ids': set(), 'augment_texts': set(), 'comp_ids': set(),
    }
    camel = {'champions': 'champion_canonical', 'items': 'item_canonical',
             'traits': 'trait_canonical'}
    for kind in ('champions', 'items', 'traits', 'augments'):
        entries = (getattr(cat, 'entities', None) or {}).get(kind) or {}
        for uid, entry in entries.items():
            display = cat.display_name(uid)
            plain = cat.name(uid)
            if type(display) is str and display:
                vocab[kind].add(display)
            if type(plain) is str and plain:
                vocab[kind].add(plain)
            if kind in camel:
                mapping = vocab[camel[kind]]
                canonical = display if type(display) is str and display else (
                    plain if type(plain) is str and plain else None)
                if canonical:
                    if type(display) is str and display:
                        mapping[display] = canonical
                    if type(plain) is str and plain:
                        mapping[plain] = canonical
            if kind == 'augments':
                vocab['augment_ids'].add(uid)
                desc = (cat.tw_descriptions or {}).get(uid) or (entry or {}).get('description', '')
                desc = desc if type(desc) is str else ''
                display = cat.display_name(uid)
                if type(display) is str and display:
                    vocab['augment_texts'].add(display + ' ' + re.sub(r'<[^>]*>|\s+', '', desc)[:180])
    vocab['comp_ids'].update(_trusted_comp_ids(cat))
    return vocab


def _vocab_map(vocab, key):
    return vocab[key]


def _catalog_vocab():
    from . import data as data_module
    pointer = data_module.DATA / 'current.json'
    try:
        stat = pointer.stat()
    except OSError as exc:
        raise ValueError('Trusted catalog unavailable for Jev request validation') from exc
    return _build_trusted_vocab(stat.st_mtime_ns, stat.st_size, os.getenv('TDE_TW') == '1')


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _canonical_name(vocab, kind, value):
    mapping = _vocab_map(vocab, kind + '_canonical') if kind in ('champion', 'item', 'trait') else {}
    if type(value) is not str:
        return None
    if kind == 'champion':
        return mapping.get(value)
    if kind == 'item':
        return mapping.get(value)
    if kind == 'trait':
        return mapping.get(value)
    return value if value in vocab[kind] else None


def _canonical_list(vocab, kind, values, *, allow_empty=True, max_items=None):
    _require(type(values) is list, 'Expected list for ' + kind)
    _require(allow_empty or bool(values), 'Empty list not allowed for ' + kind)
    if max_items is not None:
        _require(len(values) <= max_items, 'List too long for ' + kind)
    out = []
    for value in values:
        canon = _canonical_name(vocab, kind, value)
        _require(canon is not None, 'Unknown ' + kind + ' value')
        out.append(canon)
    return out


def _normalize_team_text(text, vocab):
    if type(text) is not str or len(text) > 400:
        return None
    match = re.fullmatch(
        r'\[([^\]\[]*)\](?:，節奏 ([^，%\[\]\s]{1,16}))?'
        r'(?:，本機適配 ([0-9]{1,3})%)?(?:，上次統計已有 \[([^\]\[]*)\])?\Z', text)
    if not match:
        return None
    inner, pace, fit, overlap = match.groups()
    if inner:
        parts = inner.split(', ')
        if not parts or any(not part for part in parts):
            return None
        names = [_canonical_name(vocab, 'champion', part) for part in parts]
        if any(name is None for name in names):
            return None
    else:
        names = []
    if pace is not None and pace not in JEV_PACE_VALUES:
        return None
    fit_value = None
    if fit is not None:
        fit_value = int(fit)
        if not 0 <= fit_value <= 100:
            return None
    overlap_names = None
    if overlap is not None:
        if overlap:
            parts = overlap.split(', ')
            if any(not part for part in parts):
                return None
            overlap_names = [_canonical_name(vocab, 'champion', part) for part in parts]
            if any(name is None for name in overlap_names):
                return None
        else:
            overlap_names = []
    out = '[' + ', '.join(names) + ']'
    if pace is not None:
        out += '，節奏 ' + pace
    if fit_value is not None:
        out += '，本機適配 ' + str(fit_value) + '%'
    if overlap_names is not None:
        out += '，上次統計已有 [' + ', '.join(overlap_names) + ']'
    return out


def _normalize_craft_text(text, vocab):
    if type(text) is not str or len(text) > 400:
        return None
    if text == '等待核心裝備':
        return text
    if '，預定給 ' in text:
        left, right = text.split('，預定給 ', 1)
    else:
        left, right = text, None
    if ' 合成 ' not in left:
        return None
    recipe_part, title_part = left.split(' 合成 ', 1)
    title = _canonical_name(vocab, 'item', title_part)
    if title is None:
        return None
    recipe_names = []
    if recipe_part != '':
        parts = recipe_part.split(' + ')
        if not parts or any(not part for part in parts):
            return None
        for part in parts:
            name = _canonical_name(vocab, 'item', part)
            if name is None:
                return None
            recipe_names.append(name)
    role = carrier = None
    if right is not None:
        tokens = right.split(' ')
        if not tokens or any(not token for token in tokens) or len(tokens) > 2:
            return None
        if len(tokens) == 1:
            if tokens[0] in JEV_ROLE_VALUES:
                role = tokens[0]
            else:
                carrier = _canonical_name(vocab, 'champion', tokens[0])
                if carrier is None:
                    return None
        else:
            if tokens[0] not in JEV_ROLE_VALUES:
                return None
            carrier = _canonical_name(vocab, 'champion', tokens[1])
            if carrier is None:
                return None
            role = tokens[0]
    out = ' + '.join(recipe_names) + ' 合成 ' + title
    if role is not None or carrier is not None:
        suffix = '，預定給 '
        if role is not None and carrier is not None:
            suffix += role + ' ' + carrier
        elif role is not None:
            suffix += role
        else:
            suffix += carrier
        out += suffix
    return out


def _normalize_memory_wire(memory, vocab):
    _require(type(memory) is dict and set(memory) <= JEV_MEMORY_ALLOWLIST,
             'Jev match_memory contains unexpected fields')
    _require('generation' in memory, 'match_memory missing required generation')
    gen = memory.get('generation')
    _require(type(gen) is int and 0 <= gen <= 10**9, 'Invalid match_memory generation')
    out = {'generation': gen}
    if 'core_comp' in memory:
        core = memory['core_comp']
        _require(type(core) is str and JEV_COMP_ID_RE.fullmatch(core) and core in vocab['comp_ids'],
                 'Invalid match_memory core_comp')
        out['core_comp'] = core
    if 'augments' in memory:
        augs = memory['augments']
        _require(type(augs) is list and 0 < len(augs) <= 4, 'Invalid match_memory augments')
        clean = []
        for aid in augs:
            _require(type(aid) is str and JEV_AUGMENT_ID_RE.fullmatch(aid) and aid in vocab['augment_ids'],
                     'Invalid match_memory augment id')
            if aid not in clean:
                clean.append(aid)
        out['augments'] = clean
    if 'abandoned_comps' in memory:
        rows = memory['abandoned_comps']
        _require(type(rows) is list and 0 < len(rows) <= 3, 'Invalid match_memory abandoned_comps')
        clean = []
        for row in rows:
            _require(type(row) is dict and set(row) == {'comp', 'reason'}, 'Invalid abandoned comp entry')
            comp, reason = row['comp'], row['reason']
            _require(type(comp) is str and JEV_COMP_ID_RE.fullmatch(comp) and comp in vocab['comp_ids'],
                     'Invalid abandoned comp id')
            _require(type(reason) is str and reason in ABANDON_REASONS, 'Invalid abandoned comp reason')
            entry = {'comp': comp, 'reason': reason}
            if entry not in clean:
                clean.append(entry)
        out['abandoned_comps'] = clean
    if 'recent' in memory:
        rows = memory['recent']
        _require(type(rows) is list and 0 < len(rows) <= 4, 'Invalid match_memory recent')
        clean = []
        for row in rows:
            _require(type(row) is dict and set(row) <= JEV_MEMORY_RECENT_ALLOWLIST and 'stage' in row,
                     'Invalid recent snapshot entry')
            stage = row['stage']
            _require(type(stage) is str and JEV_STAGE_RE.fullmatch(stage),
                     'Invalid recent snapshot stage')
            entry = {'stage': stage}
            for key, low, high in (('hp', 0, 9999), ('gold', 0, 9999), ('level', 0, 99), ('streak', -20, 20)):
                if key in row:
                    value = row[key]
                    _require(type(value) is int and not isinstance(value, bool) and low <= value <= high,
                             'Invalid recent snapshot value: ' + key)
                    entry[key] = value
            if 'trend' in row:
                trend = row['trend']
                _require(type(trend) is str and len(trend) <= 48 and JEV_TREND_RE.fullmatch(trend),
                         'Invalid recent snapshot trend')
                entry['trend'] = trend
            if entry not in clean:
                clean.append(entry)
        out['recent'] = clean
    _require(any(key in out for key in ('core_comp', 'augments', 'abandoned_comps', 'recent')),
             'Jev match_memory has no content fields')
    _require(len(json.dumps(out, ensure_ascii=False)) <= JEV_MEMORY_MAX_CHARS,
             'match_memory exceeds 480 char limit')
    return out


def _normalize_state_wire(state, vocab):
    _require(type(state) is dict and set(state) <= JEV_STATE_ALLOWLIST,
             'Jev state contains unexpected fields')
    _require(JEV_STATE_REQUIRED <= set(state), 'state missing required fields')
    out = {}
    goal_values = set(_GOAL_TEXT.values())
    game = state['game']
    _require(game == '聯盟戰棋', 'Invalid state game')
    out['game'] = game
    season = state['season']
    _require(type(season) is int and not isinstance(season, bool) and season > 0,
             'Invalid state season')
    _require(season == vocab.get('season'), 'Unexpected state season')
    out['season'] = season
    stage = state['stage']
    _require(type(stage) is str and JEV_STAGE_RE.fullmatch(stage), 'Invalid state stage')
    out['stage'] = stage
    goal = state['goal']
    _require(type(goal) is str and goal in goal_values, 'Invalid state goal')
    out['goal'] = goal
    if 'level' in state:
        level = state['level']
        _require(type(level) is int and not isinstance(level, bool) and 0 <= level <= 9999,
                 'Invalid numeric state field: level')
        out['level'] = level
    if 'gold' in state:
        gold = state['gold']
        _require(type(gold) is int and not isinstance(gold, bool) and 0 <= gold <= 9999,
                 'Invalid numeric state field: gold')
        out['gold'] = gold
    if 'xp_to_next_level' in state:
        val = state['xp_to_next_level']
        _require(type(val) is int and not isinstance(val, bool) and 0 <= val <= 9999,
                 'Invalid numeric state field: xp_to_next_level')
        out['xp_to_next_level'] = val
    if 'roster_cached' in state:
        _require(type(state['roster_cached']) is bool, 'Invalid roster_cached')
        out['roster_cached'] = state['roster_cached']
    for key, kind, allow_empty, max_items in (
            ('last_combat_roster', 'champion', True, 12), ('traits', 'trait', True, 12),
            ('equipped', 'item', True, 16), ('inventory', 'item', True, 16),
            ('locked_team', 'champion', False, 12), ('target_overlap', 'champion', True, 12)):
        if key in state:
            out[key] = _canonical_list(vocab, kind, state[key], allow_empty=allow_empty,
                                       max_items=max_items)
    if 'augments' in state:
        values = state['augments']
        _require(type(values) is list and len(values) <= 8, 'Invalid state list field: augments')
        clean = []
        for value in values:
            _require(type(value) is str and value in vocab['augment_texts'],
                     'Invalid state list field: augments')
            clean.append(value)
        out['augments'] = clean
    if 'last_known_stars' in state:
        stars = state['last_known_stars']
        _require(type(stars) is dict and stars, 'Invalid last_known_stars')
        clean = {}
        for name, count in stars.items():
            canon = _canonical_name(vocab, 'champion', name)
            _require(canon is not None and type(count) is int and not isinstance(count, bool)
                     and 1 <= count <= 4, 'Invalid last_known_stars entry')
            clean[canon] = count
        out['last_known_stars'] = clean
    if 'core_builds' in state:
        builds = state['core_builds']
        _require(type(builds) is list and 0 < len(builds) <= 2, 'Invalid core_builds')
        clean = []
        for row in builds:
            _require(type(row) is dict and set(row) == {'unit', 'items'}, 'Invalid core_builds entry')
            unit = _canonical_name(vocab, 'champion', row['unit'])
            _require(unit is not None, 'Invalid core_builds unit')
            items = _canonical_list(vocab, 'item', row['items'], allow_empty=False, max_items=3)
            entry = {'unit': unit, 'items': items}
            if entry not in clean:
                clean.append(entry)
        out['core_builds'] = clean
    if 'local_plan' in state:
        local = state['local_plan']
        _require(type(local) is dict and local and set(local) <= {'pace', 'levels', 'roll', 'current'},
                 'Invalid local_plan')
        pace = local.get('pace')
        _require(pace is None or (type(pace) is str and pace in JEV_PACE_VALUES),
                 'Invalid local_plan pace')
        expected = _safe_local_plan(None, stage, level, gold, pace or '')
        clean = {}
        for field in ('pace', 'levels', 'roll', 'current'):
            if field in local:
                value = local[field]
                _require(type(value) is str and field in expected and value == expected[field],
                         'Invalid local_plan field: ' + field)
                clean[field] = expected[field]
        out['local_plan'] = clean
    if 'label' in state:
        _require(state['label'] == 'fe7132a9-label', 'Invalid state label')
        out['label'] = 'fe7132a9-label'
    if 'match_memory' in state:
        out['match_memory'] = _normalize_memory_wire(state['match_memory'], vocab)
    return out


def _criteria_keys(value, *, prefix):
    _require(type(value) is dict and value, 'Invalid Jev question criteria')
    _require(value.get('unknown') == UNKNOWN_CRITERIA, 'Invalid Jev unknown criteria')
    keys = [key for key in value if key != 'unknown']
    _require(all(type(key) is str and re.fullmatch(prefix + r'[0-9]{1,2}', key) for key in keys),
             'Invalid Jev criteria keys')
    expected = [prefix + str(i) for i in range(len(keys))]
    _require(sorted(keys, key=lambda k: int(k[len(prefix):])) == expected, 'Non-contiguous criteria keys')
    return sorted(keys, key=lambda k: int(k[len(prefix):]))


def _normalize_shop_question(question, vocab):
    _require(type(question) is dict and set(question) == {'type', 'instructions', 'criteria', 'options'},
             'Invalid Jev shop question shape')
    _require(question.get('type') == 'choice', 'Invalid Jev question shape')
    _require(question.get('instructions') == JEV_PROMPTS['shop'], 'Invalid Jev question instructions')
    options = question.get('options')
    _require(type(options) is dict and 0 < len(options) <= 8, 'Invalid Jev shop options')
    opt_keys = list(options)
    _require(all(type(k) is str and re.fullmatch(r'u[0-9]{1,2}', k) for k in opt_keys),
             'Invalid shop option keys')
    _require(sorted(opt_keys, key=lambda k: int(k[1:])) == [f'u{i}' for i in range(len(opt_keys))],
             'Non-contiguous shop options')
    canonical_options = {}
    for key in sorted(opt_keys, key=lambda k: int(k[1:])):
        canon = _canonical_name(vocab, 'champion', options[key])
        _require(canon is not None, 'Invalid shop option value')
        canonical_options[key] = canon
    criteria = question.get('criteria')
    _require(type(criteria) is dict and set(criteria) == set(canonical_options) | {'unknown'},
             'Invalid Jev shop criteria')
    _require(criteria.get('unknown') == SHOP_UNKNOWN_CRITERIA, 'Invalid Jev unknown criteria')
    for key, value in canonical_options.items():
        criteria_canon = _canonical_name(vocab, 'champion', criteria.get(key))
        _require(criteria_canon == value, 'Shop criteria mismatch')
    canonical_criteria = dict(canonical_options)
    canonical_criteria['unknown'] = SHOP_UNKNOWN_CRITERIA
    return {'type': 'choice', 'instructions': JEV_PROMPTS['shop'],
            'criteria': canonical_criteria, 'options': canonical_options}


def _normalize_questions_wire(questions, state, vocab):
    _require(type(questions) is dict and questions, 'Jev questions must be a non-empty dict')
    _require(set(questions) <= set(JEV_PROMPTS), 'Jev question contains unexpected key')
    out = {}
    for key, question in questions.items():
        _require(type(key) is str and type(question) is dict, 'Invalid Jev question')
        if key == 'shop':
            out[key] = _normalize_shop_question(question, vocab)
            continue
        _require(set(question) <= {'type', 'instructions', 'criteria'}, 'Jev question unexpected fields')
        _require({'type', 'instructions', 'criteria'} <= set(question), 'Jev question missing fields')
        _require(question.get('type') == 'choice', 'Invalid Jev question shape')
        _require(question.get('instructions') == JEV_PROMPTS[key], 'Invalid Jev question instructions')
        criteria = question.get('criteria')
        ordered = _criteria_keys(criteria, prefix='c')
        values = [criteria[k] for k in ordered]
        _require(all(type(v) is str and v for v in values), 'Invalid criteria values')
        canonical_values = []
        if key == 'tempo':
            level = state.get('level')
            gold = state.get('gold')
            _require(type(level) is int and type(gold) is int, 'Tempo question missing state')
            actions = tempo_options({'level': level, 'gold': gold,
                                     'xp_to_next_level': state.get('xp_to_next_level')})
            expected = [desc for _, desc in actions]
            _require(len(values) >= 2 and values == expected, 'Invalid tempo criteria template')
            canonical_values = expected
        elif key == 'augment':
            _require(len(values) == 3, 'Invalid augment criteria count')
            for value in values:
                _require(value in vocab['augment_texts'], 'Invalid augment criteria value')
                canonical_values.append(value)
        elif key == 'team':
            _require(2 <= len(values) <= 3, 'Invalid team criteria count')
            for value in values:
                canon = _normalize_team_text(value, vocab)
                _require(canon is not None, 'Invalid team criteria value')
                canonical_values.append(canon)
        elif key == 'craft':
            _require(2 <= len(values) <= 5, 'Invalid craft criteria count')
            for value in values:
                canon = _normalize_craft_text(value, vocab)
                _require(canon is not None, 'Invalid craft criteria value')
                canonical_values.append(canon)
        canonical_criteria = {f'c{i}': value for i, value in enumerate(canonical_values)}
        canonical_criteria['unknown'] = UNKNOWN_CRITERIA
        out[key] = {'type': 'choice', 'instructions': JEV_PROMPTS[key], 'criteria': canonical_criteria}
    return out


def _clean_png_from_image(image):
    """Re-encode decoded pixels into a brand-new RGB PNG (no metadata/trailing data)."""
    from PIL import Image
    try:
        source = image.convert("RGB")
        fresh = Image.new("RGB", source.size)
        fresh.paste(source, (0, 0))
    except Exception as exc:
        raise ValueError('Invalid Jev asset image') from exc
    buffer = io.BytesIO()
    fresh.save(buffer, format="PNG")
    png = buffer.getvalue()
    return base64.b64encode(png).decode('ascii'), hashlib.sha256(png).hexdigest()


def _normalize_asset_data(data):
    _require(type(data) is str and re.fullmatch(r'[A-Za-z0-9+/=]{1,200000}', data),
             'Invalid Jev asset data')
    try:
        raw = base64.b64decode(data, validate=True)
    except Exception as exc:
        raise ValueError('Invalid Jev asset base64') from exc
    _require(raw.startswith(b'\x89PNG\r\n\x1a\n'), 'Invalid Jev asset payload')
    from PIL import Image
    try:
        with Image.open(io.BytesIO(raw)) as image:
            _require(image.format == 'PNG', 'Invalid Jev asset type')
            image.verify()
        with Image.open(io.BytesIO(raw)) as image:
            _require(image.format == 'PNG', 'Invalid Jev asset type')
            width, height = image.size
            _require(0 < width <= 1024 and 0 < height <= 256 and width * height <= 262144,
                     'Invalid Jev asset dimensions')
            return _clean_png_from_image(image)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError('Invalid Jev asset image') from exc


def _issue_asset_authorization(image, *, slot, raw, shop_units):
    canonical_b64, digest = _clean_png_from_image(image)
    token = secrets.token_hex(16)
    with _ASSET_LOCK:
        _PENDING_ASSET_AUTHS[token] = {
            'digest': digest, 'slot': slot, 'raw': raw,
            'shop_units': tuple(shop_units), 'label_ref': 'fe7132a9-label',
            'options': None,
        }
        _PENDING_ASSET_ORDER.append(token)
        while len(_PENDING_ASSET_ORDER) > _ASSET_LIMIT:
            old = _PENDING_ASSET_ORDER.pop(0)
            _PENDING_ASSET_AUTHS.pop(old, None)
    return canonical_b64, token


def _peek_pending_auth(token):
    if type(token) is not str:
        return None
    with _ASSET_LOCK:
        return _PENDING_ASSET_AUTHS.get(token)


def _bind_pending_auth_options(token, digest, options):
    with _ASSET_LOCK:
        auth = _PENDING_ASSET_AUTHS.get(token)
        if not auth or auth.get('used') or auth.get('digest') != digest:
            return False
        if auth.get('options') is not None and auth.get('options') != tuple(options):
            return False
        auth['options'] = tuple(options)
        return True


def _consume_pending_auth(token):
    if type(token) is not str:
        return None
    with _ASSET_LOCK:
        return _PENDING_ASSET_AUTHS.pop(token, None)


def _issue_prepared_receipt(canonical):
    digest = hashlib.sha256(json.dumps(canonical, ensure_ascii=False, sort_keys=True).encode('utf-8')).hexdigest()
    with _ASSET_LOCK:
        _PREPARED_ASSET_RECEIPTS[digest] = True
        _PREPARED_ASSET_ORDER.append(digest)
        while len(_PREPARED_ASSET_ORDER) > _RECEIPT_LIMIT:
            old = _PREPARED_ASSET_ORDER.pop(0)
            _PREPARED_ASSET_RECEIPTS.pop(old, None)
    return digest


def _consume_prepared_receipt(canonical):
    digest = hashlib.sha256(json.dumps(canonical, ensure_ascii=False, sort_keys=True).encode('utf-8')).hexdigest()
    with _ASSET_LOCK:
        if digest not in _PREPARED_ASSET_RECEIPTS:
            return False
        _PREPARED_ASSET_RECEIPTS.pop(digest, None)
        try:
            _PREPARED_ASSET_ORDER.remove(digest)
        except ValueError:
            pass
        return True


def _normalize_wire_body(body, *, vision_authorized=False, issue_receipt=False):
    """Validate AND reconstruct a fresh canonical payload from verified values only."""
    _require(type(body) is dict, 'Jev request body must be a dict')
    allowed_top = {'model', 'state', 'questions', 'assets'}
    extra_keys = set(body) - allowed_top
    _require(extra_keys <= {'_asset_token'}, 'Jev request body contains unexpected top-level fields')
    _require({'model', 'state', 'questions'} <= set(body), 'Jev request body missing required fields')
    _require(body.get('model') == 'jev-latest', 'Unexpected Jev model')
    vocab = _catalog_vocab()
    state = _normalize_state_wire(body.get('state'), vocab)
    questions = _normalize_questions_wire(body.get('questions'), state, vocab)
    if set(questions) - {'augment', 'shop'}:
        _require(type(state.get('level')) is int and type(state.get('gold')) is int,
                 'state missing required level/gold')
    out = {'model': 'jev-latest', 'state': state, 'questions': questions}
    asset_token = body.get('_asset_token')
    if 'assets' in body:
        _require(vision_authorized, 'Jev assets require vision authorization')
        _require(type(asset_token) is str, 'Jev assets require one-time shop authorization')
        assets = body.get('assets')
        _require(type(assets) is dict and set(assets) == {'fe7132a9-label'}, 'Invalid Jev assets')
        _require(state.get('label') == 'fe7132a9-label', 'Jev assets require matching state label')
        _require('shop' in questions, 'Jev assets require matching shop question')
        asset = assets['fe7132a9-label']
        _require(type(asset) is dict and set(asset) == {'type', 'format', 'data_base64'},
                 'Jev asset contains unexpected fields')
        _require(asset.get('type') == 'image' and asset.get('format') == 'png', 'Invalid Jev asset type')
        canonical_b64, digest = _normalize_asset_data(asset.get('data_base64'))
        auth = _consume_pending_auth(asset_token)
        _require(auth is not None, 'Unknown or reused Jev asset authorization')
        _require(auth.get('digest') == digest, 'Jev asset changed after crop authorization')
        _require(auth.get('label_ref') == state.get('label'), 'Jev asset label mismatch')
        shop_options = questions['shop'].get('options') or {}
        expected_options = tuple(str(shop_options[key]) for key in
                                 sorted(shop_options, key=lambda k: int(k[1:])))
        _require(auth.get('options') is not None and tuple(auth.get('options')) == expected_options,
                 'Jev asset shop candidates mismatch')
        out['assets'] = {'fe7132a9-label': {'type': 'image', 'format': 'png',
                                             'data_base64': canonical_b64}}
    else:
        _require(asset_token is None, 'Jev asset token without assets')
        _require('label' not in state, 'Invalid state label')
        _require('shop' not in questions, 'Orphan shop question without assets')
    if issue_receipt and 'assets' in out:
        _issue_prepared_receipt(out)
    return out


def _validate_wire_body(body, *, vision_authorized=None):
    if vision_authorized is None:
        vision_authorized = os.getenv('TDE_JEV_VISION') == '1'
    _normalize_wire_body(body, vision_authorized=vision_authorized, issue_receipt=False)


def prepare_outbound_body(body, *, vision_authorized=False):
    """Validate before budget deduction, consume one-time auth and return canonical payload."""
    return _normalize_wire_body(body, vision_authorized=vision_authorized, issue_receipt=True)


def request(body):
    guard = getattr(_REQUEST_GUARD, 'guard', None)

    def _ensure_active():
        if guard is not None and not guard():
            raise JevRequestCancelled('Jev request cancelled before connection')

    _ensure_active()
    vision = os.getenv('TDE_JEV_VISION') == '1'
    if type(body) is dict and 'assets' in body and '_asset_token' not in body:
        # Canonical payload previously validated by prepare_outbound_body: consume its
        # single-use prepared receipt after independently recomputing the canonical form.
        canonical = _normalize_wire_body_for_receipt(body, vision_authorized=vision)
        _require(_consume_prepared_receipt(canonical), 'Unprepared or reused Jev asset payload')
    else:
        canonical = _normalize_wire_body(body, vision_authorized=vision)
    headers = {'Authorization': 'Bearer ' + os.environ['TYPESAFE_API_KEY'].strip(),
               'Content-Type': 'application/json'}
    if canonical.get('assets'):
        headers['TypeSafe-Danger-Zone-Images'] = 'true'
    # Re-check current match/task/paused guards immediately before any socket factory runs.
    _ensure_active()
    conn = _connection()
    try:
        # Re-check again after adapter construction and before tunnel/TLS/request I/O.
        _ensure_active()
        uses_proxy = bool(getattr(conn, '_jev_uses_proxy', False))
        if uses_proxy:
            _establish_tunnel(conn)
            _wrap_target_tls(conn)
        elif getattr(conn, 'sock', None) is None:
            # Direct path: explicitly establish TCP + TLS before re-checking task validity.
            conn.connect()
        # Re-check after proxy CONNECT / direct connect + TLS and immediately before POST body transmission.
        _ensure_active()
        # After tunnel + TLS are established, request/response timeouts are ordinary network errors.
        conn.request('POST', '/v1/systemone', json.dumps(canonical, ensure_ascii=False).encode(), headers)
        response = conn.getresponse()
        if response.status != 200:
            raise ConnectionError(response.status)
        return json.loads(response.read(65536))
    finally:
        conn.close()


def _normalize_wire_body_for_receipt(body, *, vision_authorized=False):
    """Validate an already-canonical body without consuming any new shop authorization."""
    _require(type(body) is dict, 'Jev request body must be a dict')
    _require(set(body) <= {'model', 'state', 'questions', 'assets'},
             'Jev request body contains unexpected top-level fields')
    _require({'model', 'state', 'questions'} <= set(body), 'Jev request body missing required fields')
    _require(body.get('model') == 'jev-latest', 'Unexpected Jev model')
    vocab = _catalog_vocab()
    state = _normalize_state_wire(body.get('state'), vocab)
    questions = _normalize_questions_wire(body.get('questions'), state, vocab)
    if set(questions) - {'augment', 'shop'}:
        _require(type(state.get('level')) is int and type(state.get('gold')) is int,
                 'state missing required level/gold')
    out = {'model': 'jev-latest', 'state': state, 'questions': questions}
    if 'assets' in body:
        _require(vision_authorized, 'Jev assets require vision authorization')
        assets = body.get('assets')
        _require(type(assets) is dict and set(assets) == {'fe7132a9-label'}, 'Invalid Jev assets')
        _require(state.get('label') == 'fe7132a9-label', 'Jev assets require matching state label')
        _require('shop' in questions, 'Jev assets require matching shop question')
        asset = assets['fe7132a9-label']
        _require(type(asset) is dict and set(asset) == {'type', 'format', 'data_base64'},
                 'Jev asset contains unexpected fields')
        _require(asset.get('type') == 'image' and asset.get('format') == 'png', 'Invalid Jev asset type')
        canonical_b64, _digest = _normalize_asset_data(asset.get('data_base64'))
        out['assets'] = {'fe7132a9-label': {'type': 'image', 'format': 'png',
                                             'data_base64': canonical_b64}}
    else:
        _require('label' not in state, 'Invalid state label')
        _require('shop' not in questions, 'Orphan shop question without assets')
    return out


def _memory_text(value, limit=48):
    """Only accept bounded strings; never coerce dicts/lists/objects via str()."""
    if type(value) is not str:
        return None
    text = ' '.join(value.split())
    if not text:
        return None
    return text if len(text) <= limit else text[:max(0, limit - 1)] + '…'


def _memory_int(value, low, high):
    if type(value) is not int or not low <= value <= high:
        return None
    return value


def _safe_id(value, limit=80):
    return type(value) is str and len(value) <= limit and JEV_ID_RE.fullmatch(value) is not None


def _trusted_comp_ids(cat):
    ids = set()
    if cat is None:
        return ids
    pack = getattr(cat, 'pack', None) or {}
    for bucket in (pack.get('comps'), (pack.get('academy') or {}).get('comps')):
        if isinstance(bucket, (list, tuple)):
            for row in bucket:
                if isinstance(row, dict) and _safe_id(row.get('id'), 80):
                    ids.add(row.get('id'))
    return ids


def _allowed_comp_id(value, cat):
    if not _safe_id(value, 80) or cat is None:
        return None
    return value if value in _trusted_comp_ids(cat) else None


def _allowed_augment_id(value, cat):
    if not _safe_id(value, 80) or cat is None:
        return None
    entries = (getattr(cat, 'entities', None) or {}).get('augments') or {}
    return value if value in entries else None


def sanitize_match_memory(raw, catalog=None):
    """Project match memory through an explicit allowlist with field AND value validation."""
    if type(raw) is not dict:
        return None
    out = {}
    generation = _memory_int(raw.get('generation'), 0, 10**9)
    if generation is not None:
        out['generation'] = generation
    core = _allowed_comp_id(raw.get('core_comp'), catalog)
    if core:
        out['core_comp'] = core
    augments = []
    if type(raw.get('augments')) is list:
        for item in raw['augments']:
            aid = _allowed_augment_id(item, catalog)
            if aid and aid not in augments:
                augments.append(aid)
    if augments:
        out['augments'] = augments[-4:]
    abandoned = []
    if type(raw.get('abandoned_comps')) is list:
        for row in raw['abandoned_comps']:
            if type(row) is not dict:
                continue
            comp = _allowed_comp_id(row.get('comp'), catalog)
            if not comp:
                continue
            reason = row.get('reason')
            reason = reason if type(reason) is str and reason in ABANDON_REASONS else '原因未知'
            entry = {'comp': comp, 'reason': reason}
            if entry not in abandoned and set(entry) <= JEV_MEMORY_ABANDONED_ALLOWLIST:
                abandoned.append(entry)
    if abandoned:
        out['abandoned_comps'] = abandoned[-3:]
    recent = []
    if type(raw.get('recent')) is list:
        for row in raw['recent']:
            if type(row) is not dict:
                continue
            stage = row.get('stage')
            if type(stage) is not str:
                continue
            stage = stage.strip()
            if not JEV_STAGE_RE.fullmatch(stage):
                continue
            entry = {'stage': stage}
            for key, low, high in (('hp', 0, 9999), ('gold', 0, 9999),
                                   ('level', 0, 99), ('streak', -20, 20)):
                num = _memory_int(row.get(key), low, high)
                if num is not None:
                    entry[key] = num
            trend = row.get('trend')
            if type(trend) is str and len(trend) <= 48 and JEV_TREND_RE.fullmatch(trend.strip()):
                entry['trend'] = trend.strip()
            if entry and entry not in recent and set(entry) <= JEV_MEMORY_RECENT_ALLOWLIST:
                recent.append(entry)
    if recent:
        out['recent'] = recent[-4:]
    if not any(key in out for key in ('core_comp', 'augments', 'abandoned_comps', 'recent')):
        return None
    # Total size cap: drop oldest list entries first, never allow unbounded strings.
    while len(json.dumps(out, ensure_ascii=False)) > JEV_MEMORY_MAX_CHARS:
        if out.get('recent'):
            out['recent'].pop(0)
            if not out['recent']:
                out.pop('recent')
        elif out.get('abandoned_comps'):
            out['abandoned_comps'].pop(0)
            if not out['abandoned_comps']:
                out.pop('abandoned_comps')
        elif out.get('augments'):
            out['augments'].pop(0)
            if not out['augments']:
                out.pop('augments')
        else:
            out.pop('core_comp', None)
            if not any(key in out for key in ('core_comp', 'augments', 'abandoned_comps', 'recent')):
                return None
    return out


def choice(prompt, options):
    clean = {key: value for key, value in options.items()}
    return {'type': 'choice', 'instructions': prompt + ' 資料不足請選 unknown。',
            'criteria': {**clean, 'unknown': '證據不足或沒有合適選項'},
            'options': clean}


def experience(scan):
    # TW HUD joins the level and XP without a separator, e.g. 級810/68.
    if type(scan) is not dict:
        return None
    level = scan.get('level')
    hud = scan.get('hud_raw')
    raw = (hud.get('level_alt') if type(hud) is dict else None) or {}
    if type(raw) is not dict:
        return None
    if type(level) is not int or not 1 <= level <= 10 or (raw.get('score') or 0) < .90:
        return None
    text = raw.get('text')
    if type(text) is not str:
        return None
    match = re.fullmatch(rf'(?:等)?級{level}(\d{{1,3}})/(\d{{1,3}})', text.replace(' ', ''))
    if match:
        xp, total = map(int, match.groups())
        if 0 <= xp < total <= 200:
            return total - xp
    return None


def roster_stars(scan):
    raw_roster = scan.get('roster_ids') if isinstance(scan, dict) else None
    roster = {uid for uid in raw_roster if type(uid) is str} if isinstance(raw_roster, (list, tuple, set)) else set()
    raw_stars = scan.get('roster_stars') if isinstance(scan, dict) else None
    if not isinstance(raw_stars, dict):
        return {}
    return {uid: count for uid, count in raw_stars.items()
            if type(uid) is str and uid in roster and type(count) is int and count in (1, 2, 3, 4)}


def tempo_options(state):
    level, gold = state['level'], state['gold']
    actions = [('保留金錢', '本回合先存錢，尚未到升級或重抽節點時保留彈性')]
    if gold >= 4 and level < 10:
        remaining = state.get('xp_to_next_level')
        if remaining is None:
            actions.append(('優先買經驗值', '往下一個等級推進，升級費用未確認'))
        else:
            cost = (remaining + 3) // 4 * 4
            if cost <= gold:
                label = f'升至 {level+1} 等（估花 {cost} 金，剩 {gold-cost} 金）'
                actions.append((label, label + '，到升級節點且能保留經濟時優先考慮'))
    if gold >= 2:
        actions.append(('優先刷新商店', '目前等級適合搜核心，且陣容仍缺關鍵升星時，先重抽一次再評估'))
    return actions


_GOAL_TEXT = {
    'placement': '優先穩定進前四',
    'win': '優先爭取第一名',
    'top4': '優先爭取前四名',
}


def _known_name(cat, kind, identifier):
    if type(identifier) is not str:
        return None
    entries = (getattr(cat, 'entities', None) or {}).get(kind) or {}
    if identifier not in entries:
        return None
    value = cat.display_name(identifier)
    return value if type(value) is str and value else None


def _known_names(cat, kind, values):
    if not isinstance(values, (list, tuple, set)):
        return []
    names, ids = [], set()
    entries = (getattr(cat, 'entities', None) or {}).get(kind) or {}
    for value in values:
        if type(value) is not str or value not in entries or value in ids:
            continue
        ids.add(value)
        name = _known_name(cat, kind, value)
        if name:
            names.append(name)
    return names


def _trusted_names(cat, kind):
    entries = (getattr(cat, 'entities', None) or {}).get(kind) or {}
    return {name for identifier in entries if (name := _known_name(cat, kind, identifier))}


def _strict_int(value, low, high):
    return value if type(value) is int and low <= value <= high else None


def _filtered_state(cat, state):
    """Field-name AND field-value allowlist for the final Jev state."""
    if type(state) is not dict:
        return {}
    out = {}
    champion_names = _trusted_names(cat, 'champions')
    item_names = _trusted_names(cat, 'items')
    trait_names = _trusted_names(cat, 'traits')
    augment_names = _trusted_names(cat, 'augments')
    for key, value in state.items():
        if key not in JEV_STATE_ALLOWLIST:
            continue
        if key == 'game':
            if value == '聯盟戰棋':
                out[key] = value
        elif key == 'season':
            if type(value) is int and value == getattr(cat, 'season', None):
                out[key] = value
        elif key == 'stage':
            if type(value) is str and JEV_STAGE_RE.fullmatch(value):
                out[key] = value
        elif key == 'goal':
            if type(value) is str and value in _GOAL_TEXT.values():
                out[key] = value
        elif key in ('level', 'gold', 'xp_to_next_level'):
            num = _strict_int(value, 0, 9999)
            if num is not None:
                out[key] = num
        elif key == 'roster_cached':
            if type(value) is bool:
                out[key] = value
        elif key in ('last_combat_roster', 'locked_team', 'target_overlap'):
            if isinstance(value, list):
                clean = [v for v in value if type(v) is str and v in champion_names]
                if clean:
                    out[key] = clean
        elif key == 'traits':
            if isinstance(value, list):
                clean = [v for v in value if type(v) is str and v in trait_names]
                if clean:
                    out[key] = clean
        elif key in ('equipped', 'inventory'):
            if isinstance(value, list):
                clean = [v for v in value if type(v) is str and v in item_names]
                if clean:
                    out[key] = clean
        elif key == 'augments':
            if isinstance(value, list):
                clean = []
                for v in value:
                    if type(v) is str and any(v.startswith(name + ' ') for name in augment_names) and len(v) <= 300:
                        clean.append(v)
                if clean:
                    out[key] = clean
        elif key == 'last_known_stars':
            if type(value) is dict:
                clean = {k: v for k, v in value.items()
                         if type(k) is str and k in champion_names and type(v) is int and 1 <= v <= 4}
                if clean:
                    out[key] = clean
        elif key == 'core_builds':
            if isinstance(value, list):
                clean = []
                for row in value:
                    if type(row) is not dict:
                        continue
                    unit = row.get('unit')
                    items = row.get('items')
                    if (type(unit) is str and unit in champion_names and isinstance(items, list)
                            and all(type(it) is str and it in item_names for it in items)):
                        entry = {'unit': unit, 'items': list(items[:3])}
                        if entry not in clean:
                            clean.append(entry)
                if clean:
                    out[key] = clean
        elif key == 'local_plan':
            if type(value) is dict:
                stage = state.get('stage')
                level = state.get('level')
                gold = state.get('gold')
                if (type(stage) is str and JEV_STAGE_RE.fullmatch(stage)
                        and type(level) is int and type(gold) is int):
                    allowed = _safe_local_plan(cat, stage, level, gold, value.get('pace'))
                    clean = {}
                    for field in ('pace', 'levels', 'roll', 'current'):
                        if field in allowed and type(value.get(field)) is str and value.get(field) == allowed[field]:
                            clean[field] = allowed[field]
                    if clean:
                        out[key] = clean
        elif key == 'label':
            if type(value) is str and value == 'fe7132a9-label':
                out[key] = value
        elif key == 'match_memory':
            memory = sanitize_match_memory(value, cat)
            if memory is not None:
                out[key] = memory
    return out


def _safe_local_plan(cat, stage, level, gold, pace):
    """Recompute local plan text only from trusted fixed templates + validated numbers/enums."""
    from .overlay_model import build_comp_tempo_plan, pacing_advice
    safe_pace = pace if type(pace) is str and pace in JEV_PACE_VALUES else ''
    tempo = build_comp_tempo_plan(safe_pace, '', units=None, three_star_ids=None,
                                  catalog=cat, stage=stage)
    current = pacing_advice(stage, level, gold, safe_pace, '', units=None, hp=None)
    plan_state = {}
    if safe_pace:
        plan_state['pace'] = safe_pace
    for key, value in (('levels', tempo.get('level_line')), ('roll', tempo.get('roll_line')),
                       ('current', current)):
        if type(value) is str and 0 < len(value) <= 200:
            plan_state[key] = value
    return plan_state


def plan(scan, payload, cat, owned, goal, target, *, match_memory=None):
    """Project a small allowlist. Never serialize the scan, player data or UI."""
    if type(scan) is not dict or type(payload) is not dict:
        return None
    mode = payload.get('mode')
    stage = scan.get('stage')
    goal_text = _GOAL_TEXT.get(goal)
    if (mode not in ('locked', 'comps', 'augments') or type(stage) is not str
            or not JEV_STAGE_RE.fullmatch(stage) or not goal_text):
        return None
    name = cat.display_name
    augment_entities = (getattr(cat, 'entities', None) or {}).get('augments') or {}

    def augment(uid):
        desc = (cat.tw_descriptions or {}).get(uid) or augment_entities.get(uid, {}).get('description', '')
        desc = desc if type(desc) is str else ''
        return name(uid) + ' ' + re.sub(r'<[^>]*>|\s+', '', desc)[:180]

    owned_ids = []
    if isinstance(owned, (list, tuple, set)):
        for uid in owned:
            if type(uid) is str and uid in augment_entities and uid not in owned_ids:
                owned_ids.append(uid)
    level_i = _strict_int(scan.get('level'), 1, 11)
    gold_i = _strict_int(scan.get('gold'), 0, 9999)
    roster_names = _known_names(cat, 'champions', scan.get('roster_ids'))
    traits_raw = scan.get('traits')
    trait_names = []
    if isinstance(traits_raw, (list, tuple)):
        for t in traits_raw:
            if type(t) is not dict:
                continue
            if t.get('active', True) is not True and not t.get('active'):
                continue
            trait_name = _known_name(cat, 'traits', t.get('id'))
            if trait_name and trait_name not in trait_names:
                trait_names.append(trait_name)
    state = {'game': '聯盟戰棋', 'season': cat.season, 'stage': stage, 'goal': goal_text,
             'level': level_i, 'gold': gold_i,
             'last_combat_roster': roster_names,
             'roster_cached': scan.get('roster_cached') is True,
             'traits': trait_names,
             'equipped': sorted(_known_names(cat, 'items', scan.get('equipped_items'))),
             'inventory': sorted(_known_names(cat, 'items', scan.get('inventory_items'))),
             'augments': [augment(x) for x in owned_ids]}
    champions = (getattr(cat, 'entities', None) or {}).get('champions') or {}
    stars = {uid: count for uid, count in roster_stars(scan).items()
             if uid in champions and count in (1, 2, 3, 4)}
    if stars:
        name_map = {uid: _known_name(cat, 'champions', uid) for uid in stars}
        clean_stars = {name_map[uid]: count for uid, count in stars.items() if name_map.get(uid)}
        if clean_stars:
            state['last_known_stars'] = clean_stars
    remaining = experience(scan)
    if remaining is not None:
        state['xp_to_next_level'] = remaining
    target_units = []
    if type(target) is dict:
        locked_names = _known_names(cat, 'champions', target.get('units'))
        builds = []
        raw_builds = target.get('builds')
        if isinstance(raw_builds, (list, tuple)):
            for b in raw_builds[:2]:
                if type(b) is not dict:
                    continue
                unit_name = _known_name(cat, 'champions', b.get('unit'))
                item_names = _known_names(cat, 'items', b.get('items'))[:3]
                if unit_name and item_names:
                    builds.append({'unit': unit_name, 'items': item_names})
        if locked_names:
            state['locked_team'] = locked_names
        if builds:
            state['core_builds'] = builds
        if locked_names and roster_names:
            overlap = sorted(set(locked_names) & set(roster_names))
            if overlap:
                state['target_overlap'] = overlap
        raw_units = target.get('units') if isinstance(target.get('units'), (list, tuple)) else ()
        for uid in raw_units:
            if type(uid) is str and uid in champions and uid not in target_units:
                target_units.append(uid)
    if match_memory is not None:
        raw_memory = match_memory.jev_summary() if hasattr(match_memory, 'jev_summary') else match_memory
        memory = sanitize_match_memory(raw_memory, cat)
        if memory is not None:
            state['match_memory'] = memory
    questions, labels = {}, {}
    def add(key, prompt, pairs):
        labels[key] = {f'c{i}': title for i, (title, _) in enumerate(pairs)}
        questions[key] = {
            'type': 'choice',
            'instructions': prompt + ' 比較已知條件下的相對適配性，無法區分或都不適合才選 unknown。',
            'criteria': {**{f'c{i}': desc for i, (_, desc) in enumerate(pairs)},
                         'unknown': '選項不適用或沒有判斷依據'},
        }

    if mode == 'augments':
        ids = []
        raw_items = payload.get('items') if isinstance(payload.get('items'), (list, tuple)) else ()
        for row in raw_items:
            if type(row) is not dict:
                continue
            iid = row.get('id')
            if type(iid) is str and iid in augment_entities and iid not in ids:
                ids.append(iid)
        if len(ids) != 3 or set(ids).intersection(owned_ids):
            return None
        add('augment', '比較三個增幅對本局目標的即時收益、核心裝備缺口及經濟代價。評級只作先驗，避免重複已有增幅的效益。',
            [('增幅 ' + name(x), augment(x)) for x in ids])
    else:
        if not level_i or gold_i is None:
            return None
        if mode == 'comps':
            teams = []
            raw_items = payload.get('items') if isinstance(payload.get('items'), (list, tuple)) else ()
            for row in raw_items[:3]:
                if type(row) is not dict:
                    continue
                core = []
                raw_units = row.get('key_units') if isinstance(row.get('key_units'), (list, tuple)) else ()
                for u in raw_units:
                    if type(u) is not dict:
                        continue
                    uname = _known_name(cat, 'champions', u.get('id'))
                    if uname and uname not in core:
                        core.append(uname)
                if not core:
                    continue
                title = ' / '.join(core[:2])
                overlap = sorted(set(core) & set(state.get('last_combat_roster') or []))
                evidence = f'，上次統計已有 [{", ".join(overlap)}]' if state.get('last_combat_roster') else ''
                meta = []
                pace = row.get('pace_badge')
                if type(pace) is str and pace in JEV_PACE_VALUES:
                    meta.append('節奏 ' + pace)
                fit = row.get('fit_pct')
                if type(fit) in (int, float) and not isinstance(fit, bool) and math.isfinite(fit) and 0 <= fit <= 100:
                    meta.append(f'本機適配 {fit:.0f}%')
                detail_text = '[' + ', '.join(core) + ']' + ('，' + '，'.join(meta) if meta else '') + evidence
                teams.append(('陣容 ' + title, detail_text))
            if len(teams) > 1:
                add('team', '比較裝備、轉陣成本、羈絆與目標，優先考慮哪組核心？', teams)
        detail = payload.get('default_detail') if type(payload.get('default_detail')) is dict else {}
        if mode == 'locked':
            pace = detail.get('pace_badge')
            local_plan = _safe_local_plan(cat, stage, level_i, gold_i, pace)
            if local_plan:
                state['local_plan'] = local_plan
            crafts = []
            raw_crafts = detail.get('craftable_now') if isinstance(detail.get('craftable_now'), (list, tuple)) else ()
            for it in raw_crafts[:4]:
                if type(it) is not dict:
                    continue
                title = _known_name(cat, 'items', it.get('id'))
                if not title:
                    continue
                raw_components = it.get('component_ids') if isinstance(it.get('component_ids'), (list, tuple)) else ()
                comp_ids = [uid for uid in raw_components
                            if type(uid) is str and uid in ((cat.entities or {}).get('items') or {})]
                recipe = ' + '.join(name(uid) for uid in comp_ids)
                carrier = None
                if type(it.get('for_unit')) is str:
                    resolved = cat.resolve(it.get('for_unit'), 'champions')
                    carrier = _known_name(cat, 'champions', resolved)
                role = it.get('role') if type(it.get('role')) is str and it.get('role') in JEV_ROLE_VALUES else ''
                carrier_name = carrier or ''
                label = '合成 ' + title + (' → ' + carrier_name if carrier_name else '')
                desc = f'{recipe} 合成 {title}' + (f'，預定給 {role} {carrier_name}'.rstrip() if (role or carrier_name) else '')
                crafts.append((label, desc))
            if crafts:
                add('craft', '哪個合成選項最有利於目前的鎖定陣容？', crafts + [('保留散件', '等待核心裝備')])
        actions = tempo_options({'level': level_i, 'gold': gold_i,
                                 'xp_to_next_level': state.get('xp_to_next_level')})
        if len(actions) > 1:
            add('tempo', '選出本回合最符合陣容節奏的第一步。先對照目前階段與升級節點，再比較升級後餘額、核心星等及搜牌時機。未出現在統計中不代表缺少，勿假設血量或連敗。', actions)
    if not questions:
        return None
    safe_state = _filtered_state(cat, state)
    return {'model': 'jev-latest', 'state': safe_state, 'questions': questions}, labels


def render(response, labels, diagnostics=None):
    lines = []
    for key, options in labels.items():
        answer = response.get('answers', {}).get(key) or {}
        pick = answer.get('choice')
        confidence = answer.get('confidence')
        scores = answer.get('probabilities') or {}
        valid = set(options) | {'unknown'}
        probs = {k: v for k, v in scores.items() if k in valid and type(v) in (int, float) and 0 <= v <= 1}
        best = probs.get(pick, 0)
        margin = best - max((v for k, v in probs.items() if k != pick), default=0)
        if (answer.get('type') != 'choice' or pick not in valid or type(confidence) not in (float, int)
                or not 0 <= confidence <= 1):
            reason = 'invalid'
        elif pick == 'unknown':
            reason = 'unknown'
        elif scores and (probs.keys() != valid or margin <= 0 or abs(sum(probs.values()) - 1) > .05):
            reason = 'invalid'
        elif confidence >= (0.85 if key == 'shop' else 0.55):
            reason = 'accepted'
            lines.append(options[pick])
        elif key != 'shop' and probs.keys() == valid and best >= .50 and margin >= .15:
            reason = 'reference'
            lines.append('參考：' + options[pick])
        else:
            reason = 'uncertain'
        if diagnostics is not None:
            diagnostics[key] = dict(reason=reason, choice=pick if pick in valid else None,
                                    confidence=confidence if reason != 'invalid' else None, probabilities=probs)
            if reason in ('accepted', 'reference'):
                diagnostics[key]['recommendation'] = options[pick]
    return ' · '.join(lines)


def shop_crop(frame, scan):
    """Return only an unresolved shop name bar from a foreground game window."""
    from .board_scanner import SHOP_CARD_W_H, SHOP_CENTER_CX, SHOP_STEP_H, SHOP_NAME_W_H, load_calibration
    from PIL import Image
    if not frame.info.get('tde_window_capture') or scan.get('augment_choices'):
        return None
    units = scan.get('shop_units') or []
    if sum(bool(x) for x in units) < 2:
        return None
    cal = load_calibration()
    w, h = frame.size
    scale = cal['shop_w_scale']
    for i, (raw, uid) in enumerate(zip(scan.get('shop_raw') or [], units)):
        if i >= 5 or uid or not re.search(r'[一-龥]', raw or ''):
            continue
        x = round(w * (.5 + cal['shop_dx']) + h * (SHOP_CENTER_CX +
                  ((i - 2) * SHOP_STEP_H - SHOP_CARD_W_H / 2) * scale))
        y = round((.963 + cal['shop_dy']) * h)
        width, height = round(SHOP_NAME_W_H * scale * h), round(.031 * h)
        if .1*w < x < .9*w and .9*h < y < h and 0 < width < .2*w:
            source = frame.crop((x, y, x + width, y + height)).convert("RGB")
            clean = Image.new("RGB", source.size)
            clean.paste(source, (0, 0))
            clean_b64, token = _issue_asset_authorization(
                clean, slot=i, raw=raw, shop_units=tuple(units))
            clean._jev_asset_token = token
            clean._jev_asset_b64 = clean_b64
            return (i, raw, tuple(units)), clean
    return None


def add_review(body, labels, review, cat):
    """Attach a shop-label crop only with a live one-time shop_crop authorization."""
    (slot, raw, shop_units), image = review
    token = getattr(image, '_jev_asset_token', None) if image is not None else None
    auth = _peek_pending_auth(token)
    if not auth:
        return False
    if auth.get('slot') != slot or auth.get('raw') != raw or tuple(auth.get('shop_units') or ()) != tuple(shop_units or ()):
        return False
    try:
        canonical_b64, digest = _clean_png_from_image(image)
    except ValueError:
        return False
    if digest != auth.get('digest'):
        return False
    names = [cat.display_name(uid) for uid in cat.entities['champions']]
    names = sorted({s for s in names if set(s).intersection(raw)})[:8]
    if not names:
        return False
    if not _bind_pending_auth_options(token, digest, names):
        return False
    ref = auth.get('label_ref') or 'fe7132a9-label'
    body['assets'] = {ref: {'type': 'image', 'format': 'png', 'data_base64': canonical_b64}}
    body['_asset_token'] = token
    body['state']['label'] = ref
    options = {f'u{i}': s for i, s in enumerate(names)}
    body['questions']['shop'] = choice('只依照 label 圖片辨識商店名稱，模糊或不符請選 unknown。', options)
    labels['shop'] = {k: f'推測第 {slot+1} 格 {v}' for k, v in options.items()}
    return True


class Advisor:
    """One background call at a time. UI thread owns all policy and freshness checks."""
    def __init__(self, send=request):
        self.send = send
        self.vision = os.getenv('TDE_JEV_VISION') == '1'
        self.blocked = False
        self.results = queue.SimpleQueue()
        self.pending = None
        self.suspended = False
        self._suspended_reason = None
        self._generation = 0
        self._state_lock = _LOCK_FACTORY()
        self._reservations = {}
        self._last_event_owner = None
        self._next_call_owner = None
        self._backoff_owner = None
        self.last_dispatched = False
        self.reset()

    @classmethod
    def configured(cls):
        if os.getenv('TDE_JEV') == '1' and os.getenv('TYPESAFE_API_KEY', '').strip():
            return cls()
        return None

    def invalidate(self):
        """Invalidate in-flight/visible answers without clearing the same-match request budget."""
        with self._state_lock:
            self._generation += 1
            self.match = object()
        self.current = self.visible = None
        self.last_scan = None

    def reset(self):
        """Start a genuinely new match epoch and its fresh 24-request budget."""
        with self._state_lock:
            self._generation += 1
            self._reservations.clear()
            self.pending = None
            self.suspended = False
            self._suspended_reason = None
        self.match = object()
        self.used = 0
        self.sent = set()
        self.next_call = 0
        self.last_event = None
        self.augment_calls = {}
        self.current = self.visible = None
        self.last_scan = None
        self.notice = ''
        self.live = self.review = self.last_crop_key = None
        self.backoff = 0
        self._last_event_owner = None
        self._next_call_owner = None
        self._backoff_owner = None
        self.last_dispatched = False

    def suspend(self, reason='paused'):
        """Invalidate pending/visible work when the session pauses or becomes uncertain.

        Unstarted dispatches release their budget reservation immediately; already
        dispatched threads re-check this state before creating any connection.
        """
        with self._state_lock:
            if self.suspended and self._suspended_reason == reason:
                return False
            self.suspended = True
            self._suspended_reason = reason
            self._generation += 1
            self.match = object()
            for key, res in list(self._reservations.items()):
                if res.get('state') == 'reserved':
                    self._reservations.pop(key, None)
                    self._refund_locked(res)
            self.pending = None
        self.current = self.visible = None
        self.last_scan = None
        return True

    def resume(self):
        """Clear the pause gate after the session is active again (budget unchanged)."""
        with self._state_lock:
            if not self.suspended:
                return False
            self.suspended = False
            self._suspended_reason = None
        return True

    def _refund_locked(self, res):
        """Undo only this task's own quota increment, at most once.

        No stale snapshot is restored: stage counters are decremented by this
        task's delta, and cooldown/backoff/event fields are cleared only when
        this task still owns them (never clobbering concurrent newer tasks).
        """
        if res.get('refunded'):
            return
        res['refunded'] = True
        owner = res.get('owner')
        if res.get('mode') == 'augments':
            stage = res.get('stage')
            current = self.augment_calls.get(stage, 0)
            if current <= 1:
                self.augment_calls.pop(stage, None)
            else:
                self.augment_calls[stage] = current - 1
        else:
            if owner is not None and self._last_event_owner == owner:
                self.last_event = None
                self._last_event_owner = None
            if owner is not None and self._next_call_owner == owner:
                self.next_call = 0
                self._next_call_owner = None
        if owner is not None and self._backoff_owner == owner:
            self.backoff = 0
            self._backoff_owner = None
        self.sent.discard(res.get('dedupe_key'))
        if self.used > 0:
            self.used -= 1

    def _cancel_reservation(self, token):
        with self._state_lock:
            res = self._reservations.pop(id(token), None)
            if res is not None:
                self._refund_locked(res)
            if self.pending is token:
                self.pending = None

    def _clear_reservation(self, token):
        with self._state_lock:
            self._reservations.pop(id(token), None)

    def _token_can_send_locked(self, token):
        if self.blocked or self.suspended:
            return False
        if token[0] is not self.match:
            return False
        res = self._reservations.get(id(token))
        if res is not None:
            if res.get('refunded'):
                return False
            if res.get('generation') != self._generation:
                return False
        return True

    def _token_can_send(self, token):
        with self._state_lock:
            return self._token_can_send_locked(token)

    def _begin_request(self, token):
        with self._state_lock:
            if not self._token_can_send_locked(token):
                return None
            res = self._reservations.get(id(token))
            if res is not None:
                res['state'] = 'sending'

        def guard():
            return self._token_can_send(token)

        return guard

    def observe(self, scan, crop):
        self.live = scan
        key = crop[0] if crop and self.vision else None
        self.review = crop if key and key == self.last_crop_key else None
        self.last_crop_key = key

    def _run(self, token, body, labels):
        details = {}
        text, tokens, status = '', 0, 'cancelled'
        guard = None
        try:
            guard = self._begin_request(token)
            if guard is None:
                self._cancel_reservation(token)
            else:
                previous = getattr(_REQUEST_GUARD, 'guard', None)
                _REQUEST_GUARD.guard = guard
                try:
                    response = self.send(body)
                    text = render(response, labels, details)
                    usage = response.get('usage') or {}
                    status = 'ok' if text else 'abstain'
                    tokens = int(usage.get('input_tokens', 0)) + int(usage.get('output_tokens', 0))
                finally:
                    _REQUEST_GUARD.guard = previous
        except JevRequestCancelled:
            text, tokens, status = '', 0, 'cancelled'
            self._cancel_reservation(token)
        except ConnectionError as exc:
            code = exc.args[0] if exc.args else None
            status = f'http_{code}' if type(code) is int else 'network'
            text, tokens = '', 0
        except JevProxyConfigError:
            text, tokens, status = '', 0, 'proxy_config'
        except JevProxyConnectionError:
            text, tokens, status = '', 0, 'proxy_error'
        except Exception as exc:
            text, tokens, status = '', 0, type(exc).__name__
        finally:
            if status != 'cancelled':
                self._clear_reservation(token)
        self.results.put((token, text, status, tokens, details))

    def _drain(self, now):
        while not self.results.empty():
            token, text, status, tokens, details = self.results.get_nowait()
            if self.pending is token:
                self.pending = None
            match, key, started = token
            if status in ('http_401', 'http_403', 'http_451'):
                self.blocked = True
                self.visible = None
                self.notice = ('Jev 目前未在此地區提供服務，已使用本機建議。' if status == 'http_451'
                               else 'Jev 授權失敗，已使用本機建議。')
            elif status == 'proxy_config':
                self.blocked = True
                self.visible = None
                self.notice = 'Jev 代理配置／設定錯誤（空白、編碼或格式無效），已停止雲端請求，請檢查代理設定。'
            elif status == 'proxy_error':
                self.notice = 'Jev 代理連線失敗，不會改走直連。'
            stale = match is not self.match
            fresh = (not stale) and key == self.current and now - started <= 6
            # Always record diagnostics, including late rejections from a previous match.
            debug.record('jev.result', status=status, fresh=fresh, tokens=tokens, decisions=details,
                         mode=key[0], stage=key[1], stale=stale,
                         elapsed_ms=round((now - started) * 1000))
            if stale:
                continue
            if status not in ('ok', 'abstain', 'proxy_config', 'cancelled'):
                self.backoff = now + 45
            if self.blocked:
                # Once blocked, never adopt any later success result (regardless of ordering).
                self.visible = None
                continue
            if text and fresh:
                self.visible = (key, text, now + (10 if key[0] == 'augments' else 25))
        if self.blocked:
            self.visible = None

    def _review_for(self, scan, mode):
        review = self.review if mode in ('locked', 'comps') else None
        if review and review[0][2] != tuple(scan.get('shop_units') or ()):
            return None
        return review

    @staticmethod
    def _memory_version(match_memory):
        if match_memory is None:
            return None
        version = getattr(match_memory, 'version', None)
        if callable(version):
            try:
                value = version()
            except Exception:
                return None
            if isinstance(value, (tuple, list)):
                return tuple(value)
        generation = getattr(match_memory, 'generation', None)
        return generation if type(generation) is int else None

    def _build_identity(self, scan, payload, owned, goal, target, review, *, match_memory=None):
        """Build the dedupe/cooldown identity from only the fields that can reach a request."""
        mode = payload.get('mode')
        raw_items = payload.get('items') if isinstance(payload.get('items'), (list, tuple)) else ()
        offers = tuple(i.get('id') for i in raw_items[:3]
                       if type(i) is dict and type(i.get('id')) is str)
        detail = payload.get('default_detail') if type(payload.get('default_detail')) is dict else {}
        raw_crafts = detail.get('craftable_now') if isinstance(detail.get('craftable_now'), (list, tuple)) else ()
        crafts = tuple(i.get('id') for i in raw_crafts
                       if type(i) is dict and type(i.get('id')) is str)
        stage = scan.get('stage') if type(scan.get('stage')) is str else ''
        gold = scan.get('gold') if type(scan.get('gold')) is int else 0
        level = scan.get('level') if type(scan.get('level')) is int else None
        remaining = experience(scan)
        memory_version = self._memory_version(match_memory)
        target_id = target.get('id') if isinstance(target, dict) else None
        if mode == 'augments':
            # The modal covers the HUD. Ignore OCR drift and local ranking order.
            # identity includes memory revision for response freshness; dedupe_key excludes
            # it so gold micro-changes cannot re-bill the same augment candidates.
            candidate_part = (mode, stage, target_id, goal, tuple(owned),
                              tuple(sorted(str(x) for x in offers if type(x) is str)))
            identity = candidate_part + (memory_version,)
            return identity, candidate_part, mode, stage, gold, remaining, crafts
        traits = scan.get('traits') if isinstance(scan.get('traits'), (list, tuple)) else ()
        inventory = scan.get('inventory_items') if isinstance(scan.get('inventory_items'), (list, tuple)) else ()
        roster = scan.get('roster_ids') if isinstance(scan.get('roster_ids'), (list, tuple)) else ()
        equipped = scan.get('equipped_items') if isinstance(scan.get('equipped_items'), (list, tuple)) else ()
        identity = (mode, stage, target_id, goal, tuple(owned), offers, crafts,
                    tuple(sorted(str(t['id']) for t in traits if type(t) is dict and type(t.get('id')) is str
                                 and t.get('id') and t.get('active', True))),
                    level, gold if gold < 10 else gold // 10 + 10, review[0] if review else None,
                    tuple(sorted(str(x) for x in inventory if type(x) is str)),
                    tuple(str(x) for x in roster if type(x) is str),
                    tuple(sorted(str(x) for x in equipped if type(x) is str)))
        identity += (remaining, gold if remaining else None, tuple(sorted(roster_stars(scan).items())),
                     bool(scan.get('roster_cached')), memory_version)
        return identity, identity, mode, stage, gold, remaining, crafts

    def _within_budget(self, now, mode, stage, dedupe_key):
        """Return True only when all session, per-stage and cooldown guards allow a request."""
        if self.blocked or self.pending or now < self.backoff or self.used >= 24 or dedupe_key in self.sent:
            return False
        if mode != 'augments' and (now < self.next_call or self.used >= 20):
            return False
        # Leave at least eight requests available from stage 5 onwards.
        if mode == 'augments' and self.augment_calls.get(stage, 0) >= 3:
            return False
        if stage[:1] in ('2', '3', '4') and self.used >= {'2': 6, '3': 11, '4': 16}[stage[0]]:
            return False
        return True

    def _event_key(self, scan, mode, owned, goal, target, stage, gold, remaining, crafts):
        """Ignore routine rounds and small gold changes; preserve calls for new decisions."""
        # A newly affordable level and major round milestones warrant a new decision.
        affordable = remaining is not None and gold >= (remaining + 3) // 4 * 4
        milestone = max((m for m in ('3-2', '4-2', '4-5') if m[0] == stage[:1] and m <= stage),
                        default=stage.split('-')[0])
        return (milestone, affordable, mode, (target or {}).get('id'), goal, tuple(owned),
                scan.get('level'), crafts, tuple(scan.get('roster_ids') or ()))

    def _dispatch(self, token, body, labels, mode, stage, event, now, dedupe_key=None):
        applied_backoff = now + 2
        owner = id(token)
        with self._state_lock:
            dedupe = token[1] if dedupe_key is None else dedupe_key
            res = {
                'token': token,
                'owner': owner,
                'generation': self._generation,
                'mode': mode,
                'stage': stage,
                'dedupe_key': dedupe,
                'state': 'reserved',
                'refunded': False,
            }
            self._reservations[owner] = res
            self.pending = token
            self.used += 1
            self.sent.add(dedupe)
            self.backoff = applied_backoff
            self._backoff_owner = owner
            if mode == 'augments':
                self.augment_calls[stage] = self.augment_calls.get(stage, 0) + 1
            else:
                self.last_event = event
                self._last_event_owner = owner
                self.next_call = now + 40
                self._next_call_owner = owner
            self.last_dispatched = True
        threading.Thread(target=self._run, args=(token, body, labels), daemon=True, name='jev.advice').start()

    def advise(self, scan, payload, cat, owned, goal, target, *, now=None, match_memory=None):
        self.last_dispatched = False
        now = time.monotonic() if now is None else now
        if self.blocked:
            self.visible = None
            return ''
        mode = payload.get('mode')
        review = self._review_for(scan, mode)
        identity, dedupe_key, mode, stage, gold, remaining, crafts = self._build_identity(
            scan, payload, owned, goal, target, review, match_memory=match_memory)
        if identity != self.current:
            self.visible = None
            self.current = identity
        self._drain(now)
        if self.blocked:
            self.visible = None
            return ''
        if self.visible and now < self.visible[2]:
            return self.visible[1]
        if not self._within_budget(now, mode, stage, dedupe_key):
            return ''
        event = self._event_key(scan, mode, owned, goal, target, stage, gold, remaining, crafts)
        if mode != 'augments' and self.last_event == event and not review:
            return ''
        # Ordinary shop refreshes never trigger cloud requests.
        if self.last_scan is scan and mode != 'augments' and not review:
            return ''
        self.last_scan = scan
        job = plan(scan, payload, cat, owned, goal, target, match_memory=match_memory)
        if not job:
            return ''
        body, labels = job
        if review and not add_review(body, labels, review, cat):
            debug.record('jev.payload_rejected', reason='invalid or reused shop review image')
            return ''
        try:
            canonical_body = prepare_outbound_body(body, vision_authorized=self.vision)
        except ValueError as exc:
            debug.record('jev.payload_rejected', reason=str(exc)[:160])
            return ''
        token = (self.match, identity, now)
        self._dispatch(token, canonical_body, labels, mode, stage, event, now, dedupe_key=dedupe_key)
        return ''
