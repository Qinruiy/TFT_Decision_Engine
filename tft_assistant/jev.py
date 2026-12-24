"""Opt-in TW advice. Only locally defined choices can reach the overlay."""
import base64
import http.client
import io
import json
import os
import queue
import re
import socket
import threading
import time

from urllib.parse import urlsplit

from . import diagnostics as debug
from .data import DATA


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


class JevProxyConfigError(ValueError):
    """Raised when Jev has no usable proxy configuration; never falls back to direct."""


class JevProxyConnectionError(OSError):
    """Raised when the configured HTTP proxy refuses or fails the tunnel."""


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


def request(body):
    headers = {'Authorization': 'Bearer ' + os.environ['TYPESAFE_API_KEY'].strip(),
               'Content-Type': 'application/json'}
    if body.get('assets'):
        headers['TypeSafe-Danger-Zone-Images'] = 'true'
    conn = _connection()
    uses_proxy = bool(getattr(conn, '_jev_uses_proxy', False))
    try:
        if uses_proxy:
            _establish_tunnel(conn)
            _wrap_target_tls(conn)
        # After tunnel + TLS are established, request/response timeouts are ordinary network errors.
        conn.request('POST', '/v1/systemone', json.dumps(body, ensure_ascii=False).encode(), headers)
        response = conn.getresponse()
        if response.status != 200:
            raise ConnectionError(response.status)
        return json.loads(response.read(65536))
    finally:
        conn.close()


def _memory_text(value, limit=48):
    if value is None:
        return None
    text = ' '.join(str(value).split())
    if not text:
        return None
    return text if len(text) <= limit else text[:max(0, limit - 1)] + '…'


def _memory_int(value, low, high):
    if type(value) is not int or not low <= value <= high:
        return None
    return value


def sanitize_match_memory(raw):
    """Project match memory through an explicit allowlist and bounded-size guard."""
    if not isinstance(raw, dict):
        return None
    out = {}
    generation = _memory_int(raw.get('generation'), 0, 10**9)
    if generation is not None:
        out['generation'] = generation
    core = _memory_text(raw.get('core_comp'), 48)
    if core:
        out['core_comp'] = core
    augments = []
    if isinstance(raw.get('augments'), list):
        for item in raw['augments']:
            text = _memory_text(item, 48)
            if text and text not in augments:
                augments.append(text)
    if augments:
        out['augments'] = augments[-4:]
    abandoned = []
    if isinstance(raw.get('abandoned_comps'), list):
        for row in raw['abandoned_comps']:
            if not isinstance(row, dict):
                continue
            entry = {}
            comp = _memory_text(row.get('comp'), 48)
            reason = _memory_text(row.get('reason'), 48)
            if comp:
                entry['comp'] = comp
            if reason:
                entry['reason'] = reason
            if entry and entry not in abandoned and set(entry) <= JEV_MEMORY_ABANDONED_ALLOWLIST:
                abandoned.append(entry)
    if abandoned:
        out['abandoned_comps'] = abandoned[-3:]
    recent = []
    if isinstance(raw.get('recent'), list):
        for row in raw['recent']:
            if not isinstance(row, dict):
                continue
            entry = {}
            stage = _memory_text(row.get('stage'), 16)
            if stage:
                entry['stage'] = stage.replace(' ', '')
            for key, low, high in (('hp', 0, 9999), ('gold', 0, 9999),
                                   ('level', 0, 99), ('streak', -20, 20)):
                num = _memory_int(row.get(key), low, high)
                if num is not None:
                    entry[key] = num
            trend = _memory_text(row.get('trend'), 24)
            if trend:
                entry['trend'] = trend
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
    return {'type': 'choice', 'instructions': prompt + ' 資料不足請選 unknown。',
            'criteria': {**options, 'unknown': '證據不足或沒有合適選項'}}


def experience(scan):
    # TW HUD joins the level and XP without a separator, e.g. 級810/68.
    level = scan.get('level')
    raw = (scan.get('hud_raw') or {}).get('level_alt') or {}
    if not isinstance(level, int) or not 1 <= level <= 10 or (raw.get('score') or 0) < .90:
        return None
    match = re.fullmatch(rf'(?:等)?級{level}(\d{{1,3}})/(\d{{1,3}})', (raw.get('text') or '').replace(' ', ''))
    if match:
        xp, total = map(int, match.groups())
        if 0 <= xp < total <= 200:
            return total - xp
    return None


def roster_stars(scan):
    roster = set(scan.get('roster_ids') or ())
    return {uid: count for uid, count in (scan.get('roster_stars') or {}).items()
            if uid in roster and count in (1, 2, 3, 4)}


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


def plan(scan, payload, cat, owned, goal, target, *, match_memory=None):
    """Project a small allowlist. Never serialize the scan, player data or UI."""
    mode = payload.get('mode')
    stage = scan.get('stage') or ''
    goal_text = _GOAL_TEXT.get(goal)
    if mode not in ('locked', 'comps', 'augments') or not re.fullmatch(r'[2-9]-[1-9]', stage) or not goal_text:
        return None
    name = cat.display_name
    def augment(uid):
        desc = (cat.tw_descriptions or {}).get(uid) or cat.entities['augments'].get(uid, {}).get('description', '')
        return name(uid) + ' ' + re.sub(r'<[^>]*>|\s+', '', desc or '')[:180]

    state = {'game': '聯盟戰棋', 'season': cat.season, 'stage': stage, 'goal': goal_text,
             'level': scan.get('level'), 'gold': scan.get('gold'),
             'last_combat_roster': [name(x) for x in scan.get('roster_ids') or ()],
             'roster_cached': bool(scan.get('roster_cached')),
             'traits': [name(t['id']) for t in scan.get('traits') or () if t.get('id') and t.get('active', True)],
             'equipped': sorted(name(x) for x in scan.get('equipped_items') or ()),
             'inventory': sorted(name(x) for x in scan.get('inventory_items') or ()),
             'augments': [augment(x) for x in owned]}
    stars = roster_stars(scan)
    if stars:
        state['last_known_stars'] = {name(uid): count for uid, count in stars.items()}
    remaining = experience(scan)
    if remaining is not None:
        state['xp_to_next_level'] = remaining
    if target:
        state['locked_team'] = [name(x) for x in target.get('units', [])]
        state['core_builds'] = [{'unit': name(b['unit']), 'items': [name(x) for x in b['items'][:3]]}
                                for b in (target.get('builds') or [])[:2] if b.get('unit') and b.get('items')]
        if state['last_combat_roster']:
            state['target_overlap'] = sorted(set(state['locked_team']) & set(state['last_combat_roster']))
    if match_memory is not None:
        raw_memory = match_memory.jev_summary() if hasattr(match_memory, 'jev_summary') else match_memory
        memory = sanitize_match_memory(raw_memory)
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
        ids = [x['id'] for x in payload.get('items', []) if x.get('id') in cat.entities['augments']]
        if len(set(ids)) != 3 or set(ids).intersection(owned):
            return None
        evidence = {row['id']: ' · '.join(filter(None, (row.get('tags'), row.get('fit_summary'))))[:120]
                    for row in payload['items']}
        add('augment', '比較三個增幅對本局目標的即時收益、核心裝備缺口及經濟代價。評級只作先驗，避免重複已有增幅的效益。',
            [('增幅 ' + name(x), augment(x) + ' ' + evidence[x]) for x in ids])
    else:
        level, gold = state['level'], state['gold']
        if not level or gold is None:
            return None
        if mode == 'comps':
            teams = []
            for row in payload.get('items', [])[:3]:
                core = [name(u['id']) for u in row.get('key_units', []) if u.get('id')]
                if core:
                    title = ' / '.join(core[:2])
                    overlap = sorted(set(core) & set(state['last_combat_roster']))
                    evidence = f'，上次統計已有 {overlap}' if state['last_combat_roster'] else ''
                    teams.append(('陣容 ' + title, f"{core}，節奏 {row.get('pace_badge')}，本機適配 {row.get('fit_pct')}%" + evidence))
            if len(teams) > 1:
                add('team', '比較裝備、轉陣成本、羈絆與目標，優先考慮哪組核心？', teams)
        detail = payload.get('default_detail') or {}
        if mode == 'locked':
            schedule = detail.get('tempo_plan') or {}
            state['local_plan'] = {'pace': detail.get('pace_badge'), 'levels': schedule.get('level_line'),
                                   'roll': schedule.get('roll_line'), 'current': detail.get('pacing_hint')}
            crafts = []
            for it in (detail.get('craftable_now') or [])[:4]:
                if not it.get('id'):
                    continue
                title = name(it['id'])
                recipe = ' + '.join(name(uid) for uid in it.get('component_ids') or [])
                carrier = cat.resolve(it.get('for_unit'), 'champions') if it.get('for_unit') else None
                role = it.get('role') or ''
                carrier_name = name(carrier) if carrier else ''
                label = '合成 ' + title + (' → ' + carrier_name if carrier_name else '')
                crafts.append((label, f'{recipe} 合成 {title}，預定給 {role} {carrier_name}'))
            if crafts:
                add('craft', '哪個合成選項最有利於目前的鎖定陣容？', crafts + [('保留散件', '等待核心裝備')])
        actions = tempo_options(state)
        if len(actions) > 1:
            add('tempo', '選出本回合最符合陣容節奏的第一步。先對照目前階段與升級節點，再比較升級後餘額、核心星等及搜牌時機。未出現在統計中不代表缺少，勿假設血量或連敗。', actions)
    if not questions:
        return None
    safe_state = {key: value for key, value in state.items() if key in JEV_STATE_ALLOWLIST}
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
            return (i, raw, tuple(units)), frame.crop((x, y, x + width, y + height))
    return None


def add_review(body, labels, review, cat):
    (slot, raw, _), image = review
    names = [cat.display_name(uid) for uid in cat.entities['champions']]
    names = sorted({s for s in names if set(s).intersection(raw)})[:8]
    if not names:
        return
    data = io.BytesIO()
    image.convert('RGB').save(data, format='PNG')
    ref = 'fe7132a9-label'
    body['assets'] = {ref: {'type': 'image', 'format': 'png',
                            'data_base64': base64.b64encode(data.getvalue()).decode('ascii')}}
    body['state']['label'] = ref
    options = {f'u{i}': s for i, s in enumerate(names)}
    body['questions']['shop'] = choice('只依照 label 圖片辨識商店名稱，模糊或不符請選 unknown。', options)
    labels['shop'] = {k: f'推測第 {slot+1} 格 {v}' for k, v in options.items()}


class Advisor:
    """One background call at a time. UI thread owns all policy and freshness checks."""
    def __init__(self, send=request):
        self.send = send
        self.vision = os.getenv('TDE_JEV_VISION') == '1'
        self.blocked = False
        self.results = queue.SimpleQueue()
        self.pending = None
        self.reset()

    @classmethod
    def configured(cls):
        if os.getenv('TDE_JEV') == '1' and os.getenv('TYPESAFE_API_KEY', '').strip():
            return cls()
        return None

    def reset(self):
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

    def observe(self, scan, crop):
        self.live = scan
        key = crop[0] if crop and self.vision else None
        self.review = crop if key and key == self.last_crop_key else None
        self.last_crop_key = key

    def _run(self, token, body, labels):
        details = {}
        try:
            response = self.send(body)
            text = render(response, labels, details)
            usage = response.get('usage') or {}
            status = 'ok' if text else 'abstain'
            tokens = int(usage.get('input_tokens', 0)) + int(usage.get('output_tokens', 0))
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
        self.results.put((token, text, status, tokens, details))

    def _drain(self, now):
        while not self.results.empty():
            token, text, status, tokens, details = self.results.get_nowait()
            self.pending = None
            match, key, started = token
            if status in ('http_401', 'http_403', 'http_451'):
                self.blocked = True
                self.notice = ('Jev 目前未在此地區提供服務，已使用本機建議。' if status == 'http_451'
                               else 'Jev 授權失敗，已使用本機建議。')
            elif status == 'proxy_config':
                self.blocked = True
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
            if status not in ('ok', 'abstain', 'proxy_config'):
                self.backoff = now + 45
            if text and fresh:
                self.visible = (key, text, now + (10 if key[0] == 'augments' else 25))

    def _review_for(self, scan, mode):
        review = self.review if mode in ('locked', 'comps') else None
        if review and review[0][2] != tuple(scan.get('shop_units') or ()):
            return None
        return review

    def _build_identity(self, scan, payload, owned, goal, target, review):
        """Build the dedupe/cooldown identity from only the fields that can reach a request."""
        mode = payload.get('mode')
        offers = tuple(i.get('id') for i in payload.get('items', [])[:3])
        crafts = tuple(i.get('id') for i in (payload.get('default_detail') or {}).get('craftable_now') or [])
        stage = scan.get('stage') or ''
        gold = scan.get('gold') or 0
        remaining = experience(scan)
        if mode == 'augments':
            # The modal covers the HUD. Ignore OCR drift and local ranking order.
            identity = (mode, stage, (target or {}).get('id'), goal, tuple(owned),
                        tuple(sorted(x for x in offers if x)))
            return identity, mode, stage, gold, remaining, crafts
        identity = (mode, scan.get('stage'), (target or {}).get('id'), goal, tuple(owned), offers, crafts,
                    tuple(sorted(t['id'] for t in scan.get('traits') or [] if t.get('id') and t.get('active', True))),
                    scan.get('level'), gold if gold < 10 else gold // 10 + 10, review[0] if review else None,
                    tuple(sorted(scan.get('inventory_items') or ())), tuple(scan.get('roster_ids') or ()),
                    tuple(sorted(scan.get('equipped_items') or ())))
        identity += (remaining, gold if remaining else None, tuple(sorted(roster_stars(scan).items())),
                     bool(scan.get('roster_cached')))
        return identity, mode, stage, gold, remaining, crafts

    def _within_budget(self, now, mode, stage, identity):
        """Return True only when all session, per-stage and cooldown guards allow a request."""
        if self.blocked or self.pending or now < self.backoff or self.used >= 24 or identity in self.sent:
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

    def _dispatch(self, token, body, labels, mode, stage, event, now):
        self.pending = token
        self.used += 1
        self.sent.add(token[1])
        self.backoff = now + 2
        if mode == 'augments':
            self.augment_calls[stage] = self.augment_calls.get(stage, 0) + 1
        else:
            self.last_event = event
            self.next_call = now + 40
        threading.Thread(target=self._run, args=(token, body, labels), daemon=True, name='jev.advice').start()

    def advise(self, scan, payload, cat, owned, goal, target, *, now=None, match_memory=None):
        now = time.monotonic() if now is None else now
        mode = payload.get('mode')
        review = self._review_for(scan, mode)
        identity, mode, stage, gold, remaining, crafts = self._build_identity(
            scan, payload, owned, goal, target, review)
        if identity != self.current:
            self.visible = None
            self.current = identity
        self._drain(now)
        if self.visible and now < self.visible[2]:
            return self.visible[1]
        if not self._within_budget(now, mode, stage, identity):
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
        if review:
            add_review(body, labels, review, cat)
        token = (self.match, identity, now)
        self._dispatch(token, body, labels, mode, stage, event, now)
        return ''
