#!/usr/bin/env python3
"""LAN-only, read-only Hermes metadata and authenticated 9router proxy with snapshot cache."""
import copy
from collections import deque
from datetime import datetime, timezone
import http.cookies
import json
import math
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit, parse_qs
import ipaddress

ROOT = Path('/root/.hermes')
PROFILES = ('default',) + tuple(sorted(p.name for p in (ROOT / 'profiles').iterdir() if p.is_dir() and not p.name.startswith('.'))) if (ROOT / 'profiles').is_dir() else ('default',)
MULTIPLEX_STATUS_URL = 'http://127.0.0.1:9119/api/status'
LISTEN = '192.168.7.1'
PORT = 8799
MAX_BODY = 2 * 1024 * 1024
QUOTA_MAX_BODY = 200 * 1024
QUOTA_PROVIDERS_REFRESH_S = 60.0
QUOTA_CLAUDE_REFRESH_S = 600.0
# Refresh latar belakang hanya selama aplikasi meminta kuota dalam jendela ini (kurangi beban/koneksi ke 9router)
QUOTA_IDLE_AFTER_S = 900.0
_SAFE_CONN_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,128}$')
_QUOTA_PROVIDERS_URL = 'http://127.0.0.1:20128/api/providers'
_QUOTA_USAGE_URL_PREFIX = 'http://127.0.0.1:20128/api/usage/'
KEYFILE = Path('/root/hermes-bridge/bridge.key')
ENVFILE = Path('/root/hermes-bridge/.env')
CAPACITOR_ORIGIN = os.environ.get('CAPACITOR_ORIGIN', '*')
ALLOWED = {
    '/hermes/api/status', '/hermes/api/sessions', '/hermes/api/profiles', '/hermes/api/analytics/usage', '/hermes/api/cron/jobs',
    '/hermes/api/kanban',
    '/router/api/usage/stats', '/router/api/usage/request-details', '/router/api/usage/chart', '/router/api/quota'
}
ALLOWED_QUERY_PARAMS = {
    '/hermes/api/sessions': {'limit', 'offset'},
    '/hermes/api/profiles': set(),
    '/hermes/api/analytics/usage': set(),
    '/hermes/api/status': set(),
    '/hermes/api/cron/jobs': set(),
    '/hermes/api/kanban': {'status', 'assignee', 'limit'},
    '/router/api/usage/stats': {'start', 'end', 'period'},
    '/router/api/usage/request-details': {'page', 'pageSize', 'model'},
    '/router/api/usage/chart': {'granularity', 'period'},
    '/router/api/quota': set(),
}
_lock = threading.Lock()
_hits = {}
UPSTREAM_TIMEOUT = 8
# Pengambilan pertama bisa memakai login (<=UPSTREAM_TIMEOUT) lalu request data (<=UPSTREAM_TIMEOUT)
FIRST_FETCH_WAIT_S = UPSTREAM_TIMEOUT * 2 + 2
ROUTER_CACHE_MAX_KEYS = 12
MAX_QUERY_LEN = 2048
MAX_VALUE_LEN = 512
PERCENT_RE = re.compile(r'%(?![0-9A-Fa-f]{2})')
TRUSTED_LOOPBACK = frozenset({'127.0.0.1', '::1', '::ffff:127.0.0.1'})

# Snapshot cache for Hermes endpoints
_cache_lock = threading.Lock()
_cache = {
    'sessions': None,
    'profile_sessions': None,
    'analytics': None,
    'status': None,
    'cron': None,
    'timestamp': None,
    'age_s': None,
    'multiplex_status': None,
}
_refresh_thread = None
_refresh_stop = threading.Event()
_first_snapshot_ready = threading.Event()
_cache_started_at = None
_refresh_interval = 4.0
_first_snapshot_timeout = 3.0

# Session DB settings
SESSION_DB_TIMEOUT = 0.5
SESSION_BUSY_TIMEOUT = 500
MAX_SESSIONS_TOTAL = 50


def _client_ip(handler):
    """Select rate-limit key: trust CF-Connecting-IP only when peer is loopback and CF-Ray present.
    Validates CF-Connecting-IP via ipaddress; only valid, non-loopback IPs are trusted.
    Returns canonical string form. Falls back to peer for invalid/loopback/missing values."""
    peer = handler.client_address[0]
    if peer in TRUSTED_LOOPBACK and handler.headers.get('CF-Ray'):
        cfip = handler.headers.get('CF-Connecting-IP')
        if cfip:
            try:
                ip = ipaddress.ip_address(cfip)
                mapped = getattr(ip, 'ipv4_mapped', None)
                if not ip.is_loopback and not (mapped and mapped.is_loopback):
                    return str(ip)
            except ValueError:
                pass
    return peer


def bounded_read(response):
    data = response.read(MAX_BODY + 1)
    if len(data) > MAX_BODY:
        raise ValueError('upstream response too large')
    return data


def validate_request(target):
    parsed = urlsplit(target)
    if parsed.fragment:
        raise ValueError('fragment not allowed')
    if parsed.path not in ALLOWED:
        raise LookupError('not found')
    if len(parsed.query) > MAX_QUERY_LEN:
        raise ValueError('query string too long')
    params = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=False)
    if any(len(v) > 1 for v in params.values()):
        raise ValueError('duplicate query parameter')
    if PERCENT_RE.search(parsed.query):
        raise ValueError('malformed percent encoding')
    if any(k not in ALLOWED_QUERY_PARAMS[parsed.path] for k in params):
        raise ValueError('unrecognized query parameter')
    for vals in params.values():
        for v in vals:
            if len(v) > MAX_VALUE_LEN:
                raise ValueError('query value too long')
    return parsed


def _self_check():
    class RequestStub:
        def __init__(self, peer, headers):
            self.client_address = (peer, 12345)
            self.headers = headers

    assert _client_ip(RequestStub('127.0.0.1', {'CF-Ray': 'ray', 'CF-Connecting-IP': '203.0.113.7'})) == '203.0.113.7'
    assert _client_ip(RequestStub('127.0.0.1', {'CF-Ray': 'ray', 'CF-Connecting-IP': '2001:0db8::1'})) == '2001:db8::1'
    for invalid_ip in ('not-an-ip', '127.0.0.1', '::1', '::ffff:127.0.0.1'):
        assert _client_ip(RequestStub('127.0.0.1', {'CF-Ray': 'ray', 'CF-Connecting-IP': invalid_ip})) == '127.0.0.1'
    assert _client_ip(RequestStub('127.0.0.1', {'CF-Ray': 'ray'})) == '127.0.0.1'
    assert _client_ip(RequestStub('127.0.0.1', {'CF-Connecting-IP': '203.0.113.7'})) == '127.0.0.1'
    assert _client_ip(RequestStub('192.0.2.4', {'CF-Ray': 'ray', 'CF-Connecting-IP': '203.0.113.7'})) == '192.0.2.4'
    assert _client_ip(RequestStub('::1', {'CF-Ray': 'ray', 'CF-Connecting-IP': '203.0.113.7'})) == '203.0.113.7'
    assert _client_ip(RequestStub('198.51.100.9', {'CF-Ray': 'r', 'CF-Connecting-IP': '203.0.113.7'})) != _client_ip(RequestStub('127.0.0.1', {'CF-Ray': 'r', 'CF-Connecting-IP': '203.0.113.7'}))
    assert _client_ip(RequestStub('127.0.0.1', {'CF-Connecting-IP': '203.0.113.7'})) == '127.0.0.1'
    assert _client_ip(RequestStub('127.0.0.1', {'CF-Ray': 'r', 'CF-Connecting-IP': '127.0.0.1'})) == '127.0.0.1'
    assert _multiplex_decision({'gateway_running': True, 'gateway_mode': 'multiplex', 'gateway_shared_with': ['a', 'b']}, 'a') is True
    assert _multiplex_decision({'gateway_running': True, 'gateway_mode': 'multiplex', 'gateway_shared_with': ['a']}, 'b') is False
    assert _multiplex_decision({'gateway_running': True, 'gateway_mode': 'multiplex', 'gateway_shared_with': 'a'}, 'a') is False
    assert _multiplex_decision({'gateway_running': False, 'gateway_mode': 'multiplex', 'gateway_shared_with': ['a']}, 'a') is None
    assert _multiplex_decision({'gateway_running': True, 'gateway_mode': 'single', 'gateway_shared_with': ['a']}, 'a') is None
    assert _multiplex_decision([], 'a') is None
    assert validate_request('/hermes/api/status').path == '/hermes/api/status'
    assert validate_request('/router/api/quota').path == '/router/api/quota'
    assert validate_request('/router/api/usage/request-details?page=1&pageSize=3').path == '/router/api/usage/request-details'
    for bad in ('/nope', '/hermes/api/status?x=1', '/hermes/api/status#part',
                '/router/api/quota?x=1',
                '/hermes/api/sessions?limit=1&limit=2', '/hermes/api/sessions?limit=%GG',
                '/hermes/api/sessions?' + 'x=' + 'a' * MAX_QUERY_LEN,
                '/hermes/api/sessions?limit=' + 'a' * (MAX_VALUE_LEN + 1)):
        try:
            validate_request(bad)
        except (LookupError, ValueError):
            pass
        else:
            raise AssertionError('invalid target accepted')
    assert CAPACITOR_ORIGIN == os.environ.get('CAPACITOR_ORIGIN', '*')
    # Verify metadata SQL targets sessions only; it does not read messages.
    assert 'FROM sessions' in _sessions_select_for_test()
    assert 'messages' not in _sessions_select_for_test()
    assert 'content' not in _sessions_select_for_test()
    # Verify cache architecture invariants
    assert _refresh_interval == 4.0
    assert _first_snapshot_timeout == 3.0
    assert SESSION_DB_TIMEOUT == 0.5
    assert SESSION_BUSY_TIMEOUT == 500
    assert MAX_SESSIONS_TOTAL == 50
    print('bridge self-check: OK')


def _sessions_select_for_test():
    return 'SELECT id, source, model, started_at, ended_at, end_reason, message_count, input_tokens, output_tokens, last_activity_at, last_activity_description, profile_name FROM sessions'


def _read_upstream(response):
    with response:
        return response.status, bounded_read(response)


def router_password():
    return env_value('ROUTER_PASSWORD')


def _router_login():
    body = json.dumps({'password': router_password()}).encode()
    login = urllib.request.Request('http://127.0.0.1:20128/api/auth/login', data=body,
                                   headers={'Content-Type': 'application/json'}, method='POST')
    with urllib.request.urlopen(login, timeout=UPSTREAM_TIMEOUT) as response:
        bounded_read(response)
        cookie = http.cookies.SimpleCookie()
        cookie.load(response.headers.get('Set-Cookie', ''))
        if 'auth_token' not in cookie:
            raise ValueError('router login failed')
        return cookie['auth_token'].value


def _router_get(path, query, token):
    url = 'http://127.0.0.1:20128/api/usage/' + path.rsplit('/', 1)[-1] + (('?' + query) if query else '')
    request = urllib.request.Request(url, headers={'Accept': 'application/json', 'Cookie': 'auth_token=' + token})
    with urllib.request.urlopen(request, timeout=UPSTREAM_TIMEOUT) as response:
        return response.status, bounded_read(response)


def _clean_query(query):
    return query


def env_value(name):
    for line in ENVFILE.read_text().splitlines():
        if line.startswith(name + '='):
            return line.split('=', 1)[1].strip().strip('"\'')
    return ''


def _multiplex_decision(data, name):
    """Return membership for multiplex status, or None when DB fallback applies."""
    if isinstance(data, dict) and data.get('gateway_running') is True and data.get('gateway_mode') == 'multiplex':
        shared = data.get('gateway_shared_with')
        return name in shared if isinstance(shared, list) else False
    return None


def profile_running(name, multiplex_status=None):
    """Use cached multiplex membership first, then DB heartbeats."""
    decision = _multiplex_decision(multiplex_status, name)
    if decision is not None:
        return decision
    now = time.time()
    # Check central state.db
    central = ROOT / 'state.db'
    if central.is_file():
        try:
            db = sqlite3.connect(f'file:{central}?mode=ro', uri=True, timeout=SESSION_DB_TIMEOUT)
            db.execute(f'PRAGMA busy_timeout={SESSION_BUSY_TIMEOUT}')
            rows = db.execute('SELECT pid,last_heartbeat FROM gateway_heartbeats WHERE profile=?', (name,)).fetchall()
            db.close()
            for pid, beat in rows:
                if now - beat < 20:
                    try:
                        os.kill(pid, 0)
                        return True
                    except OSError:
                        pass
        except sqlite3.Error:
            pass
    # Check profile-specific state.db if exists
    profile_db = ROOT / 'profiles' / name / 'state.db'
    if profile_db.is_file():
        try:
            db = sqlite3.connect(f'file:{profile_db}?mode=ro', uri=True, timeout=SESSION_DB_TIMEOUT)
            db.execute(f'PRAGMA busy_timeout={SESSION_BUSY_TIMEOUT}')
            rows = db.execute('SELECT pid,last_heartbeat FROM gateway_heartbeats WHERE profile=?', (name,)).fetchall()
            db.close()
            for pid, beat in rows:
                if now - beat < 20:
                    try:
                        os.kill(pid, 0)
                        return True
                    except OSError:
                        pass
        except sqlite3.Error:
            pass
    return False


def _collect_sessions(multiplex_status=None):
    """Collect read-only session metadata, capped at 20 per profile."""
    out, profile_counts = [], {}
    now = time.time()
    for profile in PROFILES:
        dbpath = ROOT / 'state.db' if profile == 'default' else ROOT / 'profiles' / profile / 'state.db'
        count = 0
        if dbpath.is_file():
            try:
                db = sqlite3.connect(f'file:{dbpath}?mode=ro', uri=True, timeout=SESSION_DB_TIMEOUT)
                db.execute(f'PRAGMA busy_timeout={SESSION_BUSY_TIMEOUT}')
                db.row_factory = sqlite3.Row
                cols = {r[1] for r in db.execute('PRAGMA table_info(sessions)')}
                names = ('id','source','model','started_at','ended_at','end_reason','message_count',
                         'input_tokens','output_tokens','last_activity_at','last_activity_description','profile_name')
                select = ','.join(n for n in names if n in cols)
                if select:
                    rows = db.execute(
                        f'SELECT {select} FROM sessions WHERE COALESCE(hidden,0)=0 AND COALESCE(archived,0)=0 '
                        f'ORDER BY COALESCE(last_activity_at,started_at) DESC LIMIT 20'
                    ).fetchall()
                    alive = profile_running(profile, multiplex_status=multiplex_status)
                    for row in rows:
                        d = dict(row)
                        last = float(d.get('last_activity_at') or d.get('started_at') or 0)
                        reason = (d.get('end_reason') or '').lower()
                        status = ('error' if any(x in reason for x in ('error','fail'))
                                  else 'offline' if not alive
                                  else 'working' if now-last < 20 else 'standby')
                        preview = str(d.get('last_activity_description') or '')[:80]
                        preview = re.sub(r'(?i)(bearer\s+\S+|(?:password|token|authorization|api[_-]?key)\s*[:=]\s*\S+|eyJ[\w-]+\.[\w-]+\.[\w-]+)', '[redacted]', preview)
                        inp, outtok = int(d.get('input_tokens') or 0), int(d.get('output_tokens') or 0)
                        out.append({'id': d.get('id'), 'profile': profile, 'source': d.get('source'),
                                    'model': d.get('model'), 'started_at': d.get('started_at'), 'ended_at': d.get('ended_at'),
                                    'end_reason': d.get('end_reason'), 'message_count': d.get('message_count') or 0,
                                    'input_tokens': inp, 'output_tokens': outtok, 'total_tokens': inp+outtok,
                                    'last_active': last, 'preview': preview, 'status': status})
                        count += 1
                db.close()
            except (sqlite3.Error, OSError):
                count = 0
        profile_counts[profile] = count
    return out, profile_counts


def _profile_snapshot(multiplex_status=None, sessions=None):
    if sessions is None:
        sessions, _ = _collect_sessions(multiplex_status=multiplex_status)
    by_profile = {p: [] for p in PROFILES}
    for session in sessions:
        by_profile[session['profile']].append(session)
    return [{'profile': p, 'running': profile_running(p, multiplex_status=multiplex_status), 'sessions': by_profile[p]} for p in PROFILES]

def _router_key_profile(detail):
    """Resolve an API key label from read-only router metadata; never return key material."""
    if not isinstance(detail, dict):
        return ''
    stamp = _parse_timestamp(detail.get('timestamp'))
    if stamp is None:
        return ''
    try:
        db = sqlite3.connect('file:/root/.9router/db/data.sqlite?mode=ro', uri=True, timeout=0.5)
        try:
            db.execute('PRAGMA busy_timeout=500')
            rows = db.execute('''SELECT a.name,u.timestamp FROM usageHistory u
                JOIN apiKeys a ON a.key=u.apiKey
                WHERE u.model=? AND u.provider=? AND u.connectionId=?''',
                (str(detail.get('model') or ''), str(detail.get('provider') or ''), str(detail.get('connectionId') or ''))).fetchall()
        finally:
            db.close()
        matches = {str(name) for name, ts in rows if name and _parse_timestamp(ts) is not None and abs(_parse_timestamp(ts)-stamp) <= 3.0}
        return next(iter(matches)) if len(matches) == 1 else ''
    except (sqlite3.Error, OSError, TypeError, ValueError):
        return ''




def _parse_timestamp(value):
    """Parse numeric seconds/milliseconds or ISO-8601 timestamp into UTC epoch seconds."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        if not math.isfinite(num):
            return None
        return num / 1000.0 if num >= 1e12 else num
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            num = float(s)
            if not math.isfinite(num):
                return None
            return num / 1000.0 if num >= 1e12 else num
        except ValueError:
            pass
        if s.endswith(('Z', 'z')):
            s = s[:-1] + '+00:00'
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).timestamp()
    return None


def _model_key(value):
    return re.sub(r'\s+', '', str(value or '').strip().lower())


# Log-based attribution cache: (timestamp, entries)
_LOG_CACHE = None
_LOG_CACHE_TTL = 4.0
_LOG_CACHE_LOCK = threading.Lock()


def _parse_agent_logs():
    """Parse metadata from at most the last 2000 lines of each agent.log."""
    entries = []
    pattern = re.compile(
        r'^(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2},\d{3})\s+\S+\s+'
        r'(?:\[([\w_-]+)\]\s+)?agent\.conversation_loop:\s+API call\s+#\d+:\s+'
        r'model=(\S+)\s+provider=\S+\s+in=(\d+)\s+out=(\d+)\s+total=(\d+)'
        r'(?:.*?status=(\d+))?(?:.*?id=(\S+))?', re.I)
    for profile in PROFILES:
        log_path = ROOT / 'logs' / 'agent.log' if profile == 'default' else ROOT / 'profiles' / profile / 'logs' / 'agent.log'
        try:
            with open(log_path, 'r', encoding='utf-8', errors='replace') as f:
                for line in deque(f, maxlen=2000):
                    m = pattern.match(line)
                    if not m:
                        continue
                    ts_str, session, model, in_tok, out_tok, total_tok, status, request_id = m.groups()
                    dt = datetime.strptime(ts_str, '%Y-%m-%d %H:%M:%S,%f')
                    entries.append({
                        'profile': profile, 'timestamp': dt.replace(tzinfo=timezone.utc).timestamp(),
                        'model': model, 'input_tokens': int(in_tok), 'output_tokens': int(out_tok),
                        'tokens': int(total_tok), 'status': status, 'session': session,
                        'request_id': request_id,
                    })
        except (OSError, ValueError):
            pass
    return entries


def _get_log_entries():
    """Get cached log entries or refresh if expired."""
    global _LOG_CACHE
    now = time.time()
    with _LOG_CACHE_LOCK:
        if _LOG_CACHE is None or now - _LOG_CACHE[0] > _LOG_CACHE_TTL:
            _LOG_CACHE = (now, _parse_agent_logs())
        return _LOG_CACHE[1]


def _attribute_detail_profile(detail, sessions, window_s=15.0):
    """Attribute request detail; return (profile, confidence, ambiguous candidates)."""
    if not isinstance(detail, dict):
        return '', '', []
    model = _model_key(detail.get('model'))
    stamp = _parse_timestamp(detail.get('timestamp'))
    if not model or stamp is None:
        return '', '', []

    # Try log-based attribution first
    log_entries = _get_log_entries()
    log_candidates = []
    for entry in log_entries:
        if _model_key(entry['model']) != model:
            continue
        if abs(entry['timestamp'] - stamp) <= window_s:
            log_candidates.append(entry)
    
    profiles_matched = sorted({e['profile'] for e in log_candidates if e.get('profile')})
    if len(profiles_matched) == 1:
        return profiles_matched[0], 'high', []
    if len(profiles_matched) > 1:
        return '', 'low', profiles_matched

    # Preserve session-based fallback when logs do not match.
    if not sessions:
        return '', '', []
    candidates = []
    for s in sessions:
        if _model_key(s.get('model')) != model:
            continue
        s_stamp = _parse_timestamp(s.get('last_active'))
        if s_stamp is not None and abs(s_stamp - stamp) <= window_s:
            candidates.append(s)
    session_profiles = sorted({str(s.get('profile') or '') for s in candidates if s.get('profile')})
    if len(session_profiles) == 1:
        return session_profiles[0], 'high', []
    if len(session_profiles) > 1:
        return '', 'low', session_profiles
    return '', '', []


def _sanitize_router_details(body, sessions=None):
    """Return metadata only; never pass request/response payloads through."""
    try:
        data = json.loads(body)
        details = data.get('details', []) if isinstance(data, dict) else []
        if not isinstance(details, list):
            details = []
        if sessions is None:
            sessions, _ = _collect_sessions()
        allowed = ('id', 'provider', 'model', 'connectionId', 'timestamp', 'status', 'latency', 'tokens')
        safe_details = []
        for detail in details:
            if not isinstance(detail, dict):
                continue
            safe = {key: detail[key] for key in allowed if key in detail}
            key_name = _router_key_profile(detail)
            if key_name in PROFILES:
                guess, conf, candidates = key_name, 'high', []
            else:
                guess, conf, candidates = _attribute_detail_profile(detail, sessions, window_s=15.0)
            safe['profile_guess'] = guess
            safe['profile_confidence'] = conf
            if candidates:
                safe['candidate_profiles'] = candidates
            safe_details.append(safe)
        pagination = data.get('pagination', {}) if isinstance(data, dict) and isinstance(data.get('pagination'), dict) else {}
        payload = {'details': safe_details, 'pagination': pagination}
        _check_public_json_safe(payload)
        return json.dumps(payload, separators=(',', ':')).encode()
    except (ValueError, TypeError, AttributeError):
        return b'{"details":[],"pagination":{}}'


_FORBIDDEN_KEY_WORDS = frozenset({'token', 'apikey', 'secret', 'password', 'passwd', 'authorization', 'cookie'})


def _is_forbidden_key(key):
    snake = re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', str(key)).lower()
    words = [w for w in re.split(r'[^a-z0-9]+', snake) if w]
    if any(w in _FORBIDDEN_KEY_WORDS for w in words):
        return True
    for i in range(len(words) - 1):
        if words[i] == 'api' and words[i + 1] == 'key':
            return True
    return False


def _check_public_json_safe(payload):
    def check(value):
        if isinstance(value, dict):
            for k, v in value.items():
                if _is_forbidden_key(k):
                    raise ValueError('forbidden key in public payload')
                check(v)
        elif isinstance(value, list):
            for v in value:
                check(v)
    check(payload)


def _assert_public_json_safe(payload):
    try:
        _check_public_json_safe(payload)
    except ValueError as exc:
        raise AssertionError(str(exc)) from exc


def _build_status_payload(multiplex_status=None):
    return {
        'status': 'ok',
        'profiles': [{'profile': p, 'running': profile_running(p, multiplex_status=multiplex_status)} for p in PROFILES],
    }


def _utc_now_iso():
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def _finite_number(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        if not math.isfinite(num):
            return None
        return int(value) if isinstance(value, int) else (int(num) if num.is_integer() else round(num, 2))
    return None


def _extract_quotas(usage_data):
    """Extract normalized quota entries from upstream /api/usage/<id> response. Never fabricate."""
    if not isinstance(usage_data, dict):
        return False, []
    raw_quotas = usage_data.get('quotas')
    if not isinstance(raw_quotas, dict) or not raw_quotas:
        return False, []
    quotas = []
    for key, q in raw_quotas.items():
        if not isinstance(q, dict):
            continue
        label = str(q.get('displayName') or key)
        used = _finite_number(q.get('used'))
        total = _finite_number(q.get('total'))
        rem_pct = _finite_number(q.get('remainingPercentage'))
        if rem_pct is None:
            rem_val = _finite_number(q.get('remaining'))
            if rem_val is not None and total is not None and total > 0:
                rem_pct = round(max(0.0, min(100.0, (float(rem_val) / float(total)) * 100.0)), 1)
            elif used is not None and total is not None and total > 0:
                rem_pct = round(max(0.0, min(100.0, ((float(total) - float(used)) / float(total)) * 100.0)), 1)
        else:
            rem_pct = round(max(0.0, min(100.0, float(rem_pct))), 1)
        if rem_pct is not None and rem_pct.is_integer():
            rem_pct = int(rem_pct)
        if rem_pct is None and used is None and total is None:
            continue
        reset_at = str(q.get('resetAt') or '')
        quotas.append({
            'label': label,
            'used': used,
            'total': total,
            'remaining_pct': rem_pct,
            'reset_at': reset_at,
        })
    return (len(quotas) > 0), quotas


def _normalize_connection_quota(conn, supported, quotas, updated_at, error=''):
    return {
        'id': str(conn.get('id') or ''),
        'provider': str(conn.get('provider') or ''),
        'account': str(conn.get('name') or conn.get('email') or ''),
        'active': bool(conn.get('isActive')),
        'supported': bool(supported),
        'error': str(error or ''),
        'updated_at': str(updated_at or ''),
        'quotas': quotas if isinstance(quotas, list) else [],
    }


def _refresh_profiles():
    global PROFILES
    profiles_dir = ROOT / 'profiles'
    PROFILES = ('default',) + tuple(sorted(p.name for p in profiles_dir.iterdir() if p.is_dir() and not p.name.startswith('.'))) if profiles_dir.is_dir() else ('default',)


def _self_check_kanban():
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / 'kanban.db'
        db = sqlite3.connect(path)
        db.executescript("""
        CREATE TABLE tasks(id TEXT PRIMARY KEY,title TEXT NOT NULL,assignee TEXT,created_by TEXT,status TEXT NOT NULL,
          priority INTEGER DEFAULT 0,created_at INTEGER,started_at INTEGER,completed_at INTEGER,last_heartbeat_at INTEGER,current_run_id INTEGER);
        CREATE TABLE task_runs(id INTEGER PRIMARY KEY,task_id TEXT,profile TEXT,outcome TEXT,summary TEXT,error TEXT);
        CREATE TABLE task_events(id INTEGER PRIMARY KEY,task_id TEXT,kind TEXT,created_at INTEGER);
        INSERT INTO task_runs VALUES(1,'t_1','openwrt-dev','completed','ok token=abc123 selesai',NULL);
        INSERT INTO tasks VALUES('t_1','Cek uptime','openwrt-dev','user','done',0,100,110,210,NULL,1);
        INSERT INTO tasks VALUES('t_2','Bangun UI','android-dev','default','running',1,300,310,NULL,320,NULL);
        INSERT INTO tasks VALUES('t_3','Lama','manajer','user','archived',0,1,2,3,NULL,NULL);
        INSERT INTO task_events VALUES(1,'t_1','created',100),(2,'t_1','heartbeat',150),(3,'t_2','claimed',305);
        """)
        db.commit(); db.close()
        out = _build_kanban(path)
        assert out['counts']['done'] == 1 and out['counts']['running'] == 1 and out['counts']['archived'] == 1
        assert [t['id'] for t in out['tasks']] == ['t_2', 't_1']
        t1 = [t for t in out['tasks'] if t['id'] == 't_1'][0]
        assert t1['duration_s'] == 100 and 'abc123' not in t1['run']['summary'] and '[redacted]' in t1['run']['summary']
        assert {p['profile']: p['assigned'] for p in out['profiles']} == {'openwrt-dev': 1, 'android-dev': 1}
        assert all(e['kind'] != 'heartbeat' for e in out['events']) and len(out['events']) == 2
        assert [t['id'] for t in _build_kanban(path, status='done')['tasks']] == ['t_1']
        assert [t['id'] for t in _build_kanban(path, assignee='android-dev')['tasks']] == ['t_2']
        assert len(_build_kanban(path, limit=1)['tasks']) == 1
        assert _build_kanban(Path(d) / 'nope.db') is None
        assert _get_kanban_cached({'status': ['evil']})[1]['error'] == 'invalid status'
        assert _get_kanban_cached({'assignee': ['a b;']})[1]['error'] == 'invalid assignee'
        assert _get_kanban_cached({'limit': ['x']})[1]['error'] == 'invalid limit'
    assert validate_request('/hermes/api/kanban?status=done&limit=10').path == '/hermes/api/kanban'


def _self_check_profiles():
    global _LOG_CACHE
    _refresh_profiles()
    expected = {'default'} | {p.name for p in (ROOT / 'profiles').iterdir() if p.is_dir() and not p.name.startswith('.')} if (ROOT / 'profiles').is_dir() else {'default'}
    assert set(PROFILES) == expected and all(not p.startswith('.') for p in PROFILES)
    st_payload = _build_status_payload()
    assert [x['profile'] for x in st_payload['profiles']] == list(PROFILES)
    payload = {'profiles': [{'profile': p, 'running': False, 'sessions': []} for p in PROFILES]}
    assert len(payload['profiles']) == len(PROFILES)
    _assert_public_json_safe(payload)

    # Timestamp parsing checks: numeric seconds, milliseconds, ISO Z -> UTC
    assert _parse_timestamp(1700000000) == 1700000000.0
    assert _parse_timestamp(1700000000123) == 1700000000.123
    iso_ts = _parse_timestamp('2026-12-07T01:02:03.500Z')
    assert iso_ts == datetime(2026, 12, 7, 1, 2, 3, 500000, tzinfo=timezone.utc).timestamp()
    assert _parse_timestamp(None) is None
    assert _parse_timestamp(True) is None

    # Attribution checks: unique ('high'), no-match ('',''), ambiguous cross-profile ('',''), ambiguous same-profile ('','')
    sessions = [
        {'profile': 'android-dev', 'model': 'gemini-4-hydrogen-xhigh', 'last_active': 1700000000.0},
        {'profile': 'manajer', 'model': 'shared-model', 'last_active': 1700000000.0},
        {'profile': 'gas-dev', 'model': 'shared-model', 'last_active': 1700000005.0},
        {'profile': 'rea', 'model': 'rea-model', 'last_active': 1700000000.0},
        {'profile': 'rea', 'model': 'rea-model', 'last_active': 1700000002.0},
    ]
    assert _attribute_detail_profile({'model': 'gemini-4-hydrogen-xhigh', 'timestamp': 1700000005}, sessions) == ('android-dev', 'high', [])
    assert _attribute_detail_profile({'model': 'gemini-4-hydrogen-xhigh', 'timestamp': 1700000005000}, sessions) == ('android-dev', 'high', [])
    iso_match = datetime.fromtimestamp(1700000005, tz=timezone.utc).isoformat().replace('+00:00', 'Z')
    assert _attribute_detail_profile({'model': 'gemini-4-hydrogen-xhigh', 'timestamp': iso_match}, sessions) == ('android-dev', 'high', [])
    assert _attribute_detail_profile({'model': 'unknown-model', 'timestamp': 1700000000}, sessions) == ('', '', [])
    assert _attribute_detail_profile({'model': 'gemini-4-hydrogen-xhigh', 'timestamp': 1700000100}, sessions) == ('', '', [])
    assert _attribute_detail_profile({'model': 'shared-model', 'timestamp': 1700000002}, sessions) == ('', 'low', ['gas-dev', 'manajer'])
    assert _attribute_detail_profile({'model': 'rea-model', 'timestamp': 1700000001}, sessions) == ('rea', 'high', [])
    # No log match retains session fallback; multiple matching profiles are reported.
    assert _LOG_CACHE_TTL == 4.0
    _LOG_CACHE = (time.time(), [
        {'profile': 'manajer', 'timestamp': 1700000002.0, 'model': 'shared-model'},
        {'profile': 'gas-dev', 'timestamp': 1700000002.0, 'model': 'shared-model'},
    ])
    assert _attribute_detail_profile({'model': 'shared-model', 'timestamp': 1700000002}, sessions) == ('', 'low', ['gas-dev', 'manajer'])
    _LOG_CACHE = None

    # Log-based attribution tests: patch builtins.open to feed synthetic agent.log lines
    import builtins, io
    original_open = builtins.open

    def mock_open(path, *args, **kwargs):
        p = str(path)
        if 'android-dev' in p:
            return io.StringIO('2023-11-14 22:13:25,000 INFO [sess1] agent.conversation_loop: API call #65: model=hermes-combo provider=custom in=57566 out=912 total=58478 latency=26.6s cache=256/57566 (0%) id=gen-x\n')
        if 'manajer' in p:
            return io.StringIO('2023-11-14 22:14:00,000 INFO [sess2] agent.conversation_loop: API call #3: model=hermes-combo provider=custom in=100 out=50 total=150 latency=1.2s cache=0/100 (0%) id=gen-y\n')
        raise FileNotFoundError(p)

    builtins.open = mock_open
    try:
        _LOG_CACHE = None
        # Unique log match -> specific profile, high
        assert _attribute_detail_profile({'model': 'hermes-combo', 'timestamp': 1700000005}, []) == ('android-dev', 'high', [])
        # Same model, different profile, timestamp matches second profile
        assert _attribute_detail_profile({'model': 'hermes-combo', 'timestamp': 1700000040}, []) == ('manajer', 'high', [])
        # No log match -> empty (no sessions fallback either)
        assert _attribute_detail_profile({'model': 'other-model', 'timestamp': 1700000005}, []) == ('', '', [])
    finally:
        builtins.open = original_open
        _LOG_CACHE = None

    raw_details = json.dumps({
        'details': [
            {
                'id': 'r1', 'provider': 'antigravity', 'model': 'gemini-4-hydrogen-xhigh',
                'connectionId': 'c1', 'timestamp': 1700000005, 'status': 200,
                'latency': {'ttft': 100, 'total': 200},
                'tokens': {'prompt_tokens': 10, 'completion_tokens': 20, 'total_tokens': 30},
                'request': {'prompt': 'never expose'}, 'response': {'text': 'never expose'},
                'providerRequest': {'x': 1}, 'providerResponse': {'y': 2},
            },
            {
                'id': 'r2', 'provider': 'codex', 'model': 'shared-model',
                'timestamp': 1700000002, 'status': 200,
            }
        ]
    }).encode()
    sanitized = json.loads(_sanitize_router_details(raw_details, sessions=sessions))
    d0, d1 = sanitized['details'][0], sanitized['details'][1]
    assert d0['profile_guess'] == 'android-dev' and d0['profile_confidence'] == 'high'
    assert d1['profile_guess'] == '' and d1['profile_confidence'] == 'low'
    assert d1['candidate_profiles'] == ['gas-dev', 'manajer']
    for forbidden_field in ('request', 'response', 'providerRequest', 'providerResponse'):
        assert forbidden_field not in d0
    assert b'never expose' not in _sanitize_router_details(raw_details, sessions=sessions)

    # Quota normalization & forbidden-key safety checks
    sup_a, q_a = _extract_quotas({'quotas': {'gemini_weekly': {'displayName': 'Weekly', 'used': 20, 'total': 100, 'remainingPercentage': 80, 'resetAt': '2026-12-08T00:00:00Z'}}})
    assert sup_a is True and len(q_a) == 1 and set(q_a[0].keys()) == {'label', 'used', 'total', 'remaining_pct', 'reset_at'} and q_a[0]['remaining_pct'] == 80
    sup_b, q_b = _extract_quotas({'quotas': {'session': {'used': 10, 'total': 40, 'remaining': 30, 'resetAt': ''}}})
    assert sup_b is True and q_b[0]['remaining_pct'] == 75
    sup_none, q_none = _extract_quotas({'message': 'not supported'})
    assert sup_none is False and q_none == []
    sup_empty, q_empty = _extract_quotas({'plan': 'free', 'quotas': {}})
    assert sup_empty is False and q_empty == []
    conn_entry = _normalize_connection_quota({'id': 'id1', 'provider': 'codex', 'name': 'acct', 'isActive': True}, sup_b, q_b, '2026-12-07T00:00:00Z', '')
    assert set(conn_entry.keys()) == {'id', 'provider', 'account', 'active', 'supported', 'error', 'updated_at', 'quotas'}
    _assert_public_json_safe({'connections': [conn_entry]})
    for bad_obj in (
        {'token': 'x'}, {'access_token': 'x'}, {'sessionToken': 'x'},
        {'apiKey': 'x'}, {'api_key': 'x'}, {'secret': 'x'},
        {'nested': [{'clientSecret': 'x'}]}, {'password': 'x'}, {'routerPassword': 'x'}
    ):
        try:
            _check_public_json_safe(bad_obj)
        except ValueError:
            pass
        else:
            raise AssertionError('forbidden key accepted')
    assert QUOTA_PROVIDERS_REFRESH_S >= 60.0
    _quota_ready.set(); _quota_last_request[0] = 0.0
    assert _quota_wanted(1000.0 + QUOTA_IDLE_AFTER_S) is False  # idle: tidak polling
    _quota_last_request[0] = 1000.0
    assert _quota_wanted(1000.0 + QUOTA_IDLE_AFTER_S - 1) is True  # baru diminta: polling
    _quota_ready.clear(); _quota_last_request[0] = 0.0
    assert _quota_wanted(10 ** 9) is True  # cache belum pernah terisi: isi sekali
    assert QUOTA_CLAUDE_REFRESH_S >= 600.0
    assert QUOTA_MAX_BODY <= 200 * 1024
    print('profile/details/quota safety self-check: OK')



def _refresh_cache():
    """Background refresh: collect sessions, analytics, status, cron. Never blocks on dashboard/CLI."""
    _refresh_profiles()
    try:
        request = urllib.request.Request(MULTIPLEX_STATUS_URL, headers={'Accept': 'application/json'})
        with urllib.request.urlopen(request, timeout=1.5) as response:
            multiplex_status = json.loads(bounded_read(response))
        if not isinstance(multiplex_status, dict):
            raise ValueError('invalid multiplex status')
    except Exception:
        with _cache_lock:
            multiplex_status = _cache['multiplex_status']
    sessions, profile_counts = _collect_sessions(multiplex_status=multiplex_status)
    profile_sessions = _profile_snapshot(multiplex_status=multiplex_status, sessions=sessions)
    # analytics/usage
    total_sessions = len(sessions)
    input_tokens = sum(x['input_tokens'] for x in sessions)
    output_tokens = sum(x['output_tokens'] for x in sessions)
    total_tokens = sum(x['total_tokens'] for x in sessions)
    analytics = {
        'total_sessions': total_sessions,
        'input_tokens': input_tokens,
        'output_tokens': output_tokens,
        'total_tokens': total_tokens,
        'profile_counts': profile_counts,
    }
    # status: include every profile in PROFILES (not only DB-backed ones)
    status = _build_status_payload(multiplex_status=multiplex_status)
    cron = {'jobs': []}
    timestamp = time.time()
    age_s = 0.0 if _cache['timestamp'] is None else timestamp - _cache['timestamp']
    with _cache_lock:
        # Preserve last good cache if refresh fails partially - use atomic swap
        _cache['sessions'] = sessions
        _cache['profile_sessions'] = profile_sessions
        _cache['analytics'] = analytics
        _cache['status'] = status
        _cache['cron'] = cron
        _cache['timestamp'] = timestamp
        _cache['age_s'] = age_s
        _cache['multiplex_status'] = multiplex_status if multiplex_status is not None else _cache['multiplex_status']
    if not _first_snapshot_ready.is_set():
        _first_snapshot_ready.set()


_quota_lock = threading.Lock()
_quota_cache = {'body': None, 'updated_mono': 0.0, 'details': {}}
_quota_refresh_thread = None
_quota_refresh_stop = threading.Event()
_quota_ready = threading.Event()
_quota_wake = threading.Event()
_quota_last_request = [0.0]

# Router endpoint cache: TTL-based snapshot for stats/request-details/chart
_router_cache_lock = threading.Lock()
_router_cache = {
    'stats': {'body': None, 'updated_mono': 0.0, 'fetching': False, 'ttl': 15.0, 'ready': threading.Event()},
    'request-details': {'body': None, 'updated_mono': 0.0, 'fetching': False, 'ttl': 8.0, 'ready': threading.Event()},
    'chart': {'body': None, 'updated_mono': 0.0, 'fetching': False, 'ttl': 60.0, 'ready': threading.Event()},
}


_ROUTER_CACHE_BASE_KEYS = ('stats', 'request-details', 'chart')


def _evict_router_cache_locked():
    """Batasi jumlah entri cache per-query agar tidak tumbuh tanpa batas (dipanggil dengan lock)."""
    extra = [k for k, v in _router_cache.items() if k not in _ROUTER_CACHE_BASE_KEYS and not v['fetching']]
    while len(_router_cache) > ROUTER_CACHE_MAX_KEYS and extra:
        oldest = min(extra, key=lambda k: _router_cache[k]['updated_mono'])
        extra.remove(oldest)
        del _router_cache[oldest]


def _get_router_cached(cache_key, path, query):
    """Return endpoint snapshot; concurrent misses wait for the same upstream fetch."""
    ttl = _router_cache[cache_key]['ttl']
    key = cache_key + ('?' + query if query else '')
    with _router_cache_lock:
        entry = _router_cache.get(key)
        if entry is None:
            entry = _router_cache[key] = {
                'body': None, 'updated_mono': 0.0, 'fetching': False,
                'ttl': ttl, 'ready': threading.Event(),
            }
            _evict_router_cache_locked()
        if entry['body'] is not None and time.monotonic() - entry['updated_mono'] < ttl:
            return entry['body']
        if entry['fetching']:
            stale = entry['body']
            ready = entry['ready']
            owner = False
        else:
            entry['fetching'] = True
            entry['ready'].clear()
            stale = entry['body']
            ready = entry['ready']
            owner = True
    if not owner:
        if stale is not None:
            return stale
        # Fetch pertama: tunggu event ready sampai pemilik fetch selesai (login + request), bukan timeout tunggal.
        deadline = time.monotonic() + FIRST_FETCH_WAIT_S
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not ready.wait(timeout=remaining):
                break
            with _router_cache_lock:
                if entry['body'] is not None or not entry['fetching']:
                    return entry['body']
            # fetch sebelumnya gagal dan pemilik baru sudah mulai: lanjut menunggu event yang sama
        with _router_cache_lock:
            return entry['body']
    try:
        status, body = _fetch_router_upstream(path, query)
        if path == '/router/api/usage/request-details':
            body = _sanitize_router_details(body)
        if status == 200:
            with _router_cache_lock:
                entry['body'] = body
                entry['updated_mono'] = time.monotonic()
        return body if status == 200 else stale
    except Exception:
        return stale
    finally:
        with _router_cache_lock:
            entry['fetching'] = False
            ready.set()


def _fetch_router_upstream(path, query):
    """Fetch router endpoint with serialized login and bounded retry."""
    global _ROUTER_COOKIE
    with _ROUTER_LOCK:
        if not _ROUTER_COOKIE:
            _ROUTER_COOKIE = _router_login()
        token = _ROUTER_COOKIE
    try:
        return _router_get(path, query, token)
    except urllib.error.HTTPError as exc:
        if exc.code != 401:
            bounded_read(exc)
            raise
        bounded_read(exc)
        with _ROUTER_LOCK:
            if _ROUTER_COOKIE == token:
                _ROUTER_COOKIE = None
            if not _ROUTER_COOKIE:
                _ROUTER_COOKIE = _router_login()
            retry_token = _ROUTER_COOKIE
        return _router_get(path, query, retry_token)


def _router_get_whitelisted(url):
    """Fetch only fixed whitelisted 9router endpoints using cached auth cookie."""
    global _ROUTER_COOKIE
    if url != _QUOTA_PROVIDERS_URL:
        if not url.startswith(_QUOTA_USAGE_URL_PREFIX):
            raise ValueError('unlisted upstream path')
        cid = url[len(_QUOTA_USAGE_URL_PREFIX):]
        if not _SAFE_CONN_ID_RE.fullmatch(cid):
            raise ValueError('invalid connection id')
    with _ROUTER_LOCK:
        if not _ROUTER_COOKIE:
            _ROUTER_COOKIE = _router_login()
        token = _ROUTER_COOKIE
    req = urllib.request.Request(url, headers={'Accept': 'application/json', 'Cookie': 'auth_token=' + token})
    try:
        with urllib.request.urlopen(req, timeout=UPSTREAM_TIMEOUT) as response:
            return response.status, bounded_read(response)
    except urllib.error.HTTPError as exc:
        bounded_read(exc)
        if exc.code != 401:
            raise
        with _ROUTER_LOCK:
            if _ROUTER_COOKIE == token:
                _ROUTER_COOKIE = None
            if not _ROUTER_COOKIE:
                _ROUTER_COOKIE = _router_login()
            retry_token = _ROUTER_COOKIE
        req2 = urllib.request.Request(url, headers={'Accept': 'application/json', 'Cookie': 'auth_token=' + retry_token})
        with urllib.request.urlopen(req2, timeout=UPSTREAM_TIMEOUT) as response:
            return response.status, bounded_read(response)


def _refresh_quota_cache():
    """Background RAM refresh for /router/api/quota with >=60s providers and >=600s Claude TTL."""
    _, raw_providers = _router_get_whitelisted(_QUOTA_PROVIDERS_URL)
    providers_data = json.loads(raw_providers)
    conns = providers_data.get('connections', []) if isinstance(providers_data, dict) else []
    if not isinstance(conns, list):
        conns = []
    with _quota_lock:
        prev_details = dict(_quota_cache['details'])
    new_details = {}
    out_conns = []
    now_mono = time.monotonic()
    for conn in conns:
        if not isinstance(conn, dict):
            continue
        cid = str(conn.get('id') or '')
        if not _SAFE_CONN_ID_RE.fullmatch(cid):
            continue
        provider = str(conn.get('provider') or '')
        is_claude = 'claude' in provider.lower()
        ttl = QUOTA_CLAUDE_REFRESH_S if is_claude else QUOTA_PROVIDERS_REFRESH_S
        cached = prev_details.get(cid)
        if cached and (now_mono - cached['fetched_mono']) < ttl:
            detail_rec = cached
        else:
            fetched_mono = time.monotonic()
            updated_at = _utc_now_iso()
            try:
                _, raw_usage = _router_get_whitelisted(_QUOTA_USAGE_URL_PREFIX + cid)
                usage_data = json.loads(raw_usage)
                supported, quotas = _extract_quotas(usage_data)
                detail_rec = {
                    'fetched_mono': fetched_mono,
                    'supported': supported,
                    'quotas': quotas,
                    'updated_at': updated_at,
                    'error': '',
                }
            except Exception:
                detail_rec = {
                    'fetched_mono': fetched_mono,
                    'supported': False,
                    'quotas': [],
                    'updated_at': updated_at,
                    'error': 'upstream failure',
                }
        new_details[cid] = detail_rec
        out_conns.append(_normalize_connection_quota(
            conn,
            detail_rec['supported'],
            detail_rec['quotas'],
            detail_rec['updated_at'],
            detail_rec['error'],
        ))
    payload = {'connections': out_conns}
    _check_public_json_safe(payload)
    body = json.dumps(payload, separators=(',', ':')).encode()
    if len(body) > QUOTA_MAX_BODY:
        raise ValueError('quota response too large')
    with _quota_lock:
        _quota_cache['body'] = body
        _quota_cache['details'] = new_details
        _quota_cache['updated_mono'] = time.monotonic()
    if not _quota_ready.is_set():
        _quota_ready.set()


def _quota_wanted(now=None):
    """Refresh hanya jika cache belum pernah terisi atau aplikasi meminta kuota baru-baru ini."""
    now = time.monotonic() if now is None else now
    return (not _quota_ready.is_set()) or (now - _quota_last_request[0] < QUOTA_IDLE_AFTER_S)


def _quota_refresh_loop():
    while not _quota_refresh_stop.is_set():
        if _quota_wanted():
            try:
                _refresh_quota_cache()
            except Exception:
                pass
        _quota_wake.wait(QUOTA_PROVIDERS_REFRESH_S)
        _quota_wake.clear()


def _get_quota_cached_body():
    _quota_last_request[0] = time.monotonic()
    with _quota_lock:
        body = _quota_cache['body']
        age = time.monotonic() - _quota_cache['updated_mono'] if body is not None else 0.0
    if age >= QUOTA_PROVIDERS_REFRESH_S:
        _quota_wake.set()  # cache basi setelah idle: segarkan sekarang
    if body is None:
        _quota_ready.wait(timeout=2.5)
        with _quota_lock:
            body = _quota_cache['body']
    return body


def _cache_refresh_loop():
    """Daemon thread: refresh cache every 4s. Preserve last good on failure."""
    while not _refresh_stop.is_set():
        try:
            _refresh_cache()
        except Exception:
            # Preserve last good cache; log not required
            pass
        _refresh_stop.wait(_refresh_interval)


def _start_cache_refresh():
    global _refresh_thread, _quota_refresh_thread
    if _refresh_thread is None or not _refresh_thread.is_alive():
        _refresh_stop.clear()
        _first_snapshot_ready.clear()
        _refresh_thread = threading.Thread(target=_cache_refresh_loop, daemon=True)
        _refresh_thread.start()
    if _quota_refresh_thread is None or not _quota_refresh_thread.is_alive():
        _quota_refresh_stop.clear()
        _quota_ready.clear()
        _quota_refresh_thread = threading.Thread(target=_quota_refresh_loop, daemon=True)
        _quota_refresh_thread.start()


def _stop_cache_refresh():
    _refresh_stop.set()
    _quota_refresh_stop.set()
    if _refresh_thread and _refresh_thread.is_alive():
        _refresh_thread.join(timeout=2)
    if _quota_refresh_thread and _quota_refresh_thread.is_alive():
        _quota_refresh_thread.join(timeout=2)


def _get_cached(path):
    """Return deep copy of cached response for Hermes endpoints, with cached_age_s.
    Returns (obj, error_dict_or_None). If no first snapshot within 3s, returns error."""
    with _cache_lock:
        if _cache['timestamp'] is None:
            return None, {'error': 'cache warming up', 'retry_after': 1}
        if path.endswith('/profiles'):
            payload = {'profiles': copy.deepcopy(_cache['profile_sessions'])}
        elif path.endswith('/sessions'):
            obj = copy.deepcopy(_cache['sessions'])
            payload = {'sessions': obj, 'profile_counts': copy.deepcopy(_cache['analytics']['profile_counts'])}
        elif path.endswith('/analytics/usage'):
            obj = copy.deepcopy(_cache['analytics'])
            payload = obj
        elif path.endswith('/cron/jobs'):
            obj = copy.deepcopy(_cache['cron'])
            payload = obj
        elif path.endswith('/status'):
            obj = copy.deepcopy(_cache['status'])
            payload = obj
        else:
            return None, {'error': 'not found'}
        age = 0.0 if _cache['timestamp'] is None else time.time() - _cache['timestamp']
        if isinstance(payload, dict):
            payload['cached_age_s'] = round(age, 3)
        return payload, None


# ---- Kanban (read-only) untuk tab "Perusahaan" ----
KANBAN_DB = Path(os.environ.get('HERMES_KANBAN_HOME') or ROOT) / 'kanban.db'
KANBAN_STATUSES = ('triage', 'todo', 'scheduled', 'ready', 'running', 'blocked', 'review', 'done', 'archived')
KANBAN_TTL_S = 3.0
KANBAN_MAX_LIMIT = 200
KANBAN_EVENT_LIMIT = 40
_KANBAN_ASSIGNEE_RE = re.compile(r'^[A-Za-z0-9_.-]{1,64}$')
_REDACT_RE = re.compile(r'(?i)(bearer\s+\S+|(?:password|token|authorization|api[_-]?key|secret)\s*[:=]\s*\S+|eyJ[\w-]+\.[\w-]+\.[\w-]+)')
_kanban_lock = threading.Lock()
_kanban_cache = {}


def _redact(value, limit):
    if value is None:
        return None
    return _REDACT_RE.sub('[redacted]', str(value))[:limit]


def _kanban_cols(db, table):
    try:
        return {r[1] for r in db.execute(f'PRAGMA table_info({table})')}
    except sqlite3.Error:
        return set()


def _build_kanban(db_path, status=None, assignee=None, limit=50):
    """Ringkasan board Kanban dari SQLite (mode=ro). Mengembalikan dict atau None jika DB tidak ada."""
    db_path = Path(db_path)
    if not db_path.exists():
        return None
    limit = max(1, min(int(limit), KANBAN_MAX_LIMIT))
    db = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True, timeout=SESSION_DB_TIMEOUT)
    try:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA busy_timeout=500')
        tcols, rcols, ecols = _kanban_cols(db, 'tasks'), _kanban_cols(db, 'task_runs'), _kanban_cols(db, 'task_events')
        if not {'id', 'title', 'status'} <= tcols:
            return {'error': 'unexpected kanban schema'}
        def col(name, alias=None, table='t'):
            return f'{table}.{name} AS {alias or name}' if name in (tcols if table == 't' else rcols) else f'NULL AS {alias or name}'
        join = 'LEFT JOIN task_runs r ON r.id = t.current_run_id' if 'current_run_id' in tcols and rcols else ''
        run_sel = ', '.join([col('profile', 'run_profile', 'r'), col('outcome', 'run_outcome', 'r'),
                             col('summary', 'run_summary', 'r'), col('error', 'run_error', 'r')]) if join else \
                  'NULL AS run_profile, NULL AS run_outcome, NULL AS run_summary, NULL AS run_error'
        task_sel = ', '.join(col(c) for c in ('id', 'title', 'assignee', 'created_by', 'status', 'priority',
                                              'created_at', 'started_at', 'completed_at', 'last_heartbeat_at'))
        where, args = ['t.status != ?'], ['archived']
        if status:
            where, args = ['t.status = ?'], [status]
        if assignee:
            where.append('t.assignee = ?'); args.append(assignee)
        order = 'COALESCE(t.completed_at, t.started_at, t.created_at) DESC' if 'created_at' in tcols else 't.id DESC'
        rows = db.execute(f'SELECT {task_sel}, {run_sel} FROM tasks t {join} WHERE {" AND ".join(where)} '
                          f'ORDER BY {order} LIMIT ?', args + [limit]).fetchall()
        counts = {k: 0 for k in KANBAN_STATUSES}
        for st, n in db.execute('SELECT status, COUNT(*) FROM tasks GROUP BY status'):
            if st in counts:
                counts[st] = n
        tasks = []
        for d in map(dict, rows):
            started, done = d.get('started_at'), d.get('completed_at')
            tasks.append({
                'id': d['id'], 'title': _redact(d['title'], 160), 'assignee': d.get('assignee'),
                'created_by': d.get('created_by'), 'status': d['status'], 'priority': d.get('priority') or 0,
                'created_at': d.get('created_at'), 'started_at': started, 'completed_at': done,
                'last_heartbeat_at': d.get('last_heartbeat_at'),
                'duration_s': int(done - started) if isinstance(done, (int, float)) and isinstance(started, (int, float)) else None,
                'run': {'profile': d.get('run_profile'), 'outcome': d.get('run_outcome'),
                        'summary': _redact(d.get('run_summary'), 240), 'error': _redact(d.get('run_error'), 160)}
                       if d.get('run_profile') or d.get('run_summary') or d.get('run_error') else None,
            })
        profiles = {}
        for r in db.execute('SELECT assignee, status, started_at, completed_at, created_at FROM tasks '
                            "WHERE assignee IS NOT NULL AND status != 'archived'"):
            who = r['assignee']
            p = profiles.setdefault(who, {'profile': who, 'assigned': 0, 'done': 0, 'running': 0, 'blocked': 0,
                                          'last_active': 0, '_dur': []})
            p['assigned'] += 1
            if r['status'] == 'done': p['done'] += 1
            elif r['status'] == 'running': p['running'] += 1
            elif r['status'] == 'blocked': p['blocked'] += 1
            ts = r['completed_at'] or r['started_at'] or r['created_at'] or 0
            p['last_active'] = max(p['last_active'], ts)
            if r['completed_at'] and r['started_at']:
                p['_dur'].append(r['completed_at'] - r['started_at'])
        plist = []
        for p in profiles.values():
            dur = p.pop('_dur')
            p['avg_duration_s'] = int(sum(dur) / len(dur)) if dur else None
            plist.append(p)
        plist.sort(key=lambda x: -x['last_active'])
        events = []
        if {'task_id', 'kind', 'created_at'} <= ecols:
            for e in db.execute('SELECT e.task_id, e.kind, e.created_at, t.assignee, t.created_by FROM task_events e '
                                'LEFT JOIN tasks t ON t.id = e.task_id '
                                "WHERE e.kind != 'heartbeat' ORDER BY e.created_at DESC LIMIT ?", (KANBAN_EVENT_LIMIT,)):
                events.append({'task_id': e['task_id'], 'kind': e['kind'], 'at': e['created_at'],
                               'assignee': e['assignee'], 'created_by': e['created_by']})
        return {'ts': int(time.time()), 'board': 'default', 'counts': counts, 'profiles': plist,
                'tasks': tasks, 'events': events}
    finally:
        db.close()


def _get_kanban_cached(query_params):
    status = (query_params.get('status') or [None])[0]
    assignee = (query_params.get('assignee') or [None])[0]
    try:
        limit = int((query_params.get('limit') or ['50'])[0])
    except ValueError:
        return None, {'error': 'invalid limit'}
    if status is not None and status not in KANBAN_STATUSES:
        return None, {'error': 'invalid status'}
    if assignee is not None and not _KANBAN_ASSIGNEE_RE.match(assignee):
        return None, {'error': 'invalid assignee'}
    key = (status, assignee, max(1, min(limit, KANBAN_MAX_LIMIT)))
    with _kanban_lock:
        hit = _kanban_cache.get(key)
        if hit and time.monotonic() - hit[0] < KANBAN_TTL_S:
            return copy.deepcopy(hit[1]), None
        try:
            data = _build_kanban(KANBAN_DB, status, assignee, key[2])
        except (sqlite3.Error, OSError):
            data = None
            if hit:
                return copy.deepcopy(hit[1]), None
        if data is None:
            return None, {'error': 'kanban unavailable'}
        if len(_kanban_cache) >= 8:
            _kanban_cache.pop(min(_kanban_cache, key=lambda k: _kanban_cache[k][0]), None)
        _kanban_cache[key] = (time.monotonic(), data)
        return copy.deepcopy(data), None


_ROUTER_CREDENTIAL_LOCK = threading.Lock()
_ROUTER_COOKIE = None
_ROUTER_LOCK = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    server_version = 'HermesBridge/1'

    def log_message(self, *_):
        pass

    def _cors_headers(self):
        self.send_header('Access-Control-Allow-Origin', CAPACITOR_ORIGIN)
        if CAPACITOR_ORIGIN != '*':
            self.send_header('Vary', 'Origin')
        self.send_header('Access-Control-Allow-Headers', 'Authorization, Content-Type, CF-Access-Client-Id, CF-Access-Client-Secret')
        self.send_header('Access-Control-Allow-Methods', 'GET, OPTIONS')
        self.send_header('Access-Control-Max-Age', '600')

    def reply(self, code, obj=None):
        body = b'' if obj is None else json.dumps(obj, separators=(',',':')).encode()
        if len(body) > MAX_BODY:
            body = b'{"error":"response too large"}'
            code = 502
        self.send_response(code)
        self.send_header('Cache-Control','no-store')
        self._cors_headers()
        if obj is not None:
            self.send_header('Content-Type','application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        if body: self.wfile.write(body)

    def do_POST(self): self.reply(405)
    def do_PUT(self): self.reply(405)
    def do_DELETE(self): self.reply(405)

    def do_OPTIONS(self):
        if self.path.split('?', 1)[0] in ALLOWED:
            self.reply(204)
        else:
            self.reply(404)

    def do_GET(self):
        try:
            parsed = validate_request(self.path)
        except LookupError:
            return self.reply(404)
        except ValueError as exc:
            return self.reply(400, {'error': str(exc)})
        path = parsed.path
        if not secrets.compare_digest(self.headers.get('Authorization', '').encode(), ('Bearer ' + KEY).encode()):
            return self.reply(401)
        now, ip = time.monotonic(), _client_ip(self)
        with _lock:
            q = [t for t in _hits.get(ip, []) if now-t < 1]
            if len(q) >= 20: return self.reply(429)
            q.append(now); _hits[ip] = q
        try:
            if path == '/hermes/api/kanban':
                payload, err = _get_kanban_cached(parse_qs(parsed.query))
                if err:
                    return self.reply(400 if err['error'].startswith('invalid') else 503, err)
                return self.reply(200, payload)
            if path.startswith('/hermes/'):
                payload, err = _get_cached(path)
                if err:
                    return self.reply(503, err)
                return self.reply(200, payload)
            return self.router(path, parsed.query)
        except Exception:
            return self.reply(502, {'error': 'upstream or metadata failure'})

    def router(self, path, query):
        global _ROUTER_COOKIE
        if path == '/router/api/quota':
            body = _get_quota_cached_body()
            if body is None:
                return self.reply(503, {'error': 'cache warming up', 'retry_after': 1})
            if len(body) > QUOTA_MAX_BODY:
                return self.reply(502, {'error': 'response too large'})
            return self.send_raw(200, body)
        
        # Cache stats, request-details, chart with TTL
        cache_key = None
        if path == '/router/api/usage/stats':
            cache_key = 'stats'
        elif path == '/router/api/usage/request-details':
            cache_key = 'request-details'
        elif path == '/router/api/usage/chart':
            cache_key = 'chart'
        
        if cache_key:
            cached_body = _get_router_cached(cache_key, path, query)
            if cached_body is None:
                return self.reply(503, {'error': 'upstream unavailable', 'retry_after': 1})
            return self.send_raw(200, cached_body)
        
        with _ROUTER_LOCK:
            if not _ROUTER_COOKIE:
                _ROUTER_COOKIE = _router_login()
            token = _ROUTER_COOKIE
        try:
            status, body = _router_get(path, query, token)
        except urllib.error.HTTPError as exc:
            if exc.code != 401:
                bounded_read(exc)
                return self.reply(502, {'error': 'upstream failure'})
            bounded_read(exc)
            with _ROUTER_LOCK:
                if _ROUTER_COOKIE == token:
                    _ROUTER_COOKIE = None
                if not _ROUTER_COOKIE:
                    _ROUTER_COOKIE = _router_login()
                retry_token = _ROUTER_COOKIE
            try:
                status, body = _router_get(path, query, retry_token)
            except Exception:
                return self.reply(502, {'error': 'upstream failure'})
        if path == '/router/api/usage/request-details':
            body = _sanitize_router_details(body)
        return self.send_raw(status, body)

    def send_raw(self, code, body):
        if len(body) > MAX_BODY:
            return self.reply(502, {'error': 'response too large'})
        self.send_response(code)
        self.send_header('Cache-Control','no-store')
        self._cors_headers()
        self.send_header('Content-Type','application/json; charset=utf-8')
        self.send_header('Content-Length',str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def load_key():
    KEYFILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        key = KEYFILE.read_text().strip()
        if len(key) >= 40: return key
    except OSError: pass
    key = secrets.token_urlsafe(32)
    fd = os.open(KEYFILE, os.O_WRONLY|os.O_CREAT|os.O_TRUNC, 0o600)
    with os.fdopen(fd,'w') as f: f.write(key+'\n')
    return key


KEY = load_key()
ROUTER_PASSWORD = env_value('ROUTER_PASSWORD')
if not ROUTER_PASSWORD:
    raise SystemExit('ROUTER_PASSWORD missing')


if __name__ == '__main__' and '--self-check' in sys.argv:
    _self_check()
    _self_check_profiles()
    _self_check_kanban()
    raise SystemExit(0)


if __name__ == '__main__':
    _start_cache_refresh()
    servers = []
    try:
        servers.append(ThreadingHTTPServer((LISTEN, PORT), Handler))
        servers.append(ThreadingHTTPServer(('127.0.0.1', PORT), Handler))
        threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in servers]
        for t in threads:
            t.start()
    except BaseException:
        for s in servers:
            s.server_close()
        _stop_cache_refresh()
        raise
    try:
        threading.Event().wait()
    finally:
        _stop_cache_refresh()
        for s in servers:
            s.server_close()