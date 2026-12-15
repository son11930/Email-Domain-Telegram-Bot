import hashlib
import hmac
import json
import logging
import re
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.requests import ClientDisconnect

from team_mail_bot.admin_web import SupabaseAuth, create_app
from team_mail_bot.config import Settings
from team_mail_bot.core import UNITS, AppService
from team_mail_bot.logging_utils import RedactingFormatter
from team_mail_bot.models import Base
from team_mail_bot.payment_gateway import PaymentGatewayClient

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_service():
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return engine, AppService(sessionmaker(engine, expire_on_commit=False))


def _make_settings(**overrides):
    base = {
        'supabase_url': 'https://example.supabase.co',
        'supabase_publishable_key': 'public',
        'web_admin_subjects': frozenset({'admin-sub'}),
        'public_base_url': 'https://testserver',
        'owner_id': 1,
        'session_secret': 'a' * 40,
        'allowed_hosts': ('testserver',),
        'store_api_key': 'store-secret-key-1234',
        'max_order_quantity': 100,
        'payment_gateway_configured': True,
        'payment_gateway_webhook_secret': 'whsec-secret-key-1234',
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _make_client(service, handler=None, *, auth_client=None, **settings_overrides):
    gw = None
    if handler is not None:
        gw = PaymentGatewayClient(
            'http://127.0.0.1:3000/api/v1', 'TEAM_MAIL:raw-secret-123',
            client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
    app = create_app(service, _make_settings(**settings_overrides), auth_client=auth_client, gateway=gw)
    return TestClient(app, base_url='https://testserver')


def test_c3_cross_platform_isolation_and_strict_json_ints():
    engine, service = _make_service()
    try:
        service.ensure_user(101, 'TG Victim', platform='telegram')
        service.adjust_credit(1, 101, target_units=100_000_000, reason='seed', request_key='seed-101')
        service.import_emails(1, 'e1@example.com')
        c = _make_client(service, lambda req: httpx.Response(201, json={'success': True, 'data': {'order': {'id': 'x'}}}))
        hdr = {'X-Store-API-Key': 'store-secret-key-1234'}

        assert c.post('/api/v1/store/users/sync', headers=hdr, json={'user_id': 101, 'name': 'Hijack'}).status_code == 409
        assert c.get('/api/v1/store/users/101', headers=hdr).status_code == 409
        assert c.post('/api/v1/store/orders', headers=hdr, json={'user_id': 101, 'quantity': 1, 'request_key': 'k1'}).status_code == 409
        assert c.post('/api/v1/store/topups', headers=hdr, json={'user_id': 101, 'amount_baht': 100}).status_code == 409

        # Strict JSON int rejects booleans and floats
        assert c.post('/api/v1/store/users/sync', headers=hdr, json={'user_id': True}).status_code == 400
        assert c.post('/api/v1/store/users/sync', headers=hdr, json={'user_id': 1.5}).status_code == 400
        assert c.post('/api/v1/store/orders', headers=hdr, json={'user_id': 500, 'quantity': True, 'request_key': 'k2'}).status_code == 400
        assert c.post('/api/v1/store/topups', headers=hdr, json={'user_id': False, 'amount_baht': 100}).status_code == 400
        assert c.post('/api/v1/store/guest-checkout', headers=hdr, json={'quantity': True}).status_code == 400
    finally:
        engine.dispose()


def test_m2_store_topup_validates_before_ensure_user_and_bounds_usdt():
    engine, service = _make_service()
    try:
        called = []
        c = _make_client(service, lambda req: (called.append(req), httpx.Response(201, json={'success': True, 'data': {'order': {'id': 'gw-u1', 'uniqueAmountUsdt': '10.1234'}}}))[1])
        hdr = {'X-Store-API-Key': 'store-secret-key-1234'}

        assert c.post('/api/v1/store/topups', headers=hdr, json={'user_id': 9001, 'amount_baht': 0}).status_code == 400
        assert c.post('/api/v1/store/topups', headers=hdr, json={'user_id': 9002, 'payment_method': 'USDT_BEP20', 'amount_usdt': '10.12345'}).status_code == 400
        assert c.post('/api/v1/store/topups', headers=hdr, json={'user_id': 9003, 'payment_method': 'USDT_BEP20', 'amount_usdt': True}).status_code == 400
        assert c.post('/api/v1/store/topups', headers=hdr, json={'user_id': 9004, 'payment_method': 'USDT_BEP20', 'amount_usdt': '10001'}).status_code == 400
        assert called == []
        assert service.list_users(platform='web') == []

        ok = c.post('/api/v1/store/topups', headers=hdr, json={'user_id': 9005, 'payment_method': 'USDT_BEP20', 'amount_usdt': '10.1234'})
        assert ok.status_code == 201
        assert len(service.list_users(platform='web')) == 1
    finally:
        engine.dispose()


def test_m1_store_topup_status_checks_local_web_owner_and_allowlists_fields():
    engine, service = _make_service()
    try:
        exp = datetime.now(UTC) + timedelta(minutes=10)
        service.ensure_user(101, 'TG', platform='telegram')
        service.create_gateway_topup(
            101, gateway_order_id='gw-tg-only', order_ref='TG-101-1',
            payment_method='BANK_TRANSFER', currency='THB', amount_satang=10000,
            credited_units=3 * UNITS, expires_at=exp, platform='telegram',
        )
        service.ensure_user(555, 'Web', platform='web')
        service.create_gateway_topup(
            555, gateway_order_id='gw-web-ok', order_ref='WEB-555-1',
            payment_method='BANK_TRANSFER', currency='THB', amount_satang=10000,
            credited_units=3 * UNITS, expires_at=exp, platform='web',
        )
        gw_calls = []

        def handler(req):
            gw_calls.append(req.url.path)
            return httpx.Response(200, json={
                'success': True,
                'data': {'order': {
                    'id': 'gw-web-ok', 'order_ref': 'WEB-555-1', 'status': 'PENDING',
                    'internalSecret': 'do-not-leak', 'customerIp': '1.2.3.4',
                }},
            })

        c = _make_client(service, handler)
        hdr = {'X-Store-API-Key': 'store-secret-key-1234'}
        assert c.get('/api/v1/store/topups/gw-tg-only/status', headers=hdr).status_code == 404
        assert c.get('/api/v1/store/topups/gw-unknown/status', headers=hdr).status_code == 404
        assert gw_calls == []

        ok = c.get('/api/v1/store/topups/gw-web-ok/status', headers=hdr)
        assert ok.status_code == 200
        gw_order = ok.json()['gateway_order']
        assert gw_order['id'] == 'gw-web-ok'
        assert 'internalSecret' not in gw_order
        assert 'customerIp' not in gw_order
    finally:
        engine.dispose()


def test_m2_webhook_hmac_signature_replay_window_and_immutable_order_ref():
    engine, service = _make_service()
    try:
        service.ensure_user(555, 'Web', platform='web')
        service.create_gateway_topup(
            555, gateway_order_id='gw-wh-1', order_ref='WEB-555-ORIG',
            payment_method='BANK_TRANSFER', currency='THB', amount_satang=10000,
            credited_units=3 * UNITS, expires_at=datetime.now(UTC) + timedelta(minutes=10),
            platform='web',
        )
        c = _make_client(service)
        secret = 'whsec-secret-key-1234'
        payload = json.dumps({'event': 'order.paid', 'order': {'id': 'gw-wh-1', 'order_ref': 'GUEST-99-EVIL'}}).encode()

        old_ts = str(int(time.time()) - 400)
        old_sig = hmac.new(secret.encode(), f'{old_ts}.{payload.decode()}'.encode(), hashlib.sha256).hexdigest()
        assert c.post('/webhooks/payment-paid', content=payload, headers={
            'Content-Type': 'application/json', 'X-Webhook-Timestamp': old_ts, 'X-Webhook-Signature': old_sig,
        }).status_code == 401

        now_ts = str(int(time.time()))
        assert c.post('/webhooks/payment-paid', content=payload, headers={
            'Content-Type': 'application/json', 'X-Webhook-Timestamp': now_ts, 'X-Webhook-Signature': 'deadbeef',
        }).status_code == 401

        good_sig = hmac.new(secret.encode(), f'{now_ts}.{payload.decode()}'.encode(), hashlib.sha256).hexdigest()
        res = c.post('/webhooks/payment-paid', content=payload, headers={
            'Content-Type': 'application/json', 'X-Webhook-Timestamp': now_ts, 'X-Webhook-Signature': good_sig,
        })
        assert res.status_code == 200
        assert service.get_gateway_topup('gw-wh-1')['order_ref'] == 'WEB-555-ORIG'
    finally:
        engine.dispose()


def _guest_gateway_handler(state):
    def handler(req):
        if req.method == 'POST':
            state['seq'] += 1
            body = json.loads(req.content.decode())
            return httpx.Response(201, json={
                'success': True,
                'data': {'order': {
                    'id': f'gw-g-{state["seq"]}', 'order_ref': body['orderRef'],
                    'uniqueAmountBaht': '15.00',
                    'expires_at': (datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
                }},
            })
        return httpx.Response(200, json={
            'success': True,
            'data': {'order': {'id': req.url.path.split('/')[-2], 'status': 'PAID' if state['paid'] else 'PENDING'}},
        })
    return handler


def test_c4_h2_guest_checkout_ip_validation_token_locked_price_and_stock_exhaustion():
    engine, service = _make_service()
    try:
        service.import_emails(1, 'g1@example.com\ng2@example.com')
        state = {'paid': False, 'seq': 0}
        c = _make_client(service, _guest_gateway_handler(state))
        hdr = {'X-Store-API-Key': 'store-secret-key-1234'}

        assert c.post('/api/v1/store/guest-checkout', headers=hdr, json={'quantity': 1, 'customer_ip': 'not-an-ip'}).status_code == 400
        r1 = c.post('/api/v1/store/guest-checkout', headers=hdr, json={'quantity': 1, 'customer_ip': '203.0.113.10'})
        assert r1.status_code == 201
        tok1, gid1 = r1.json()['guest_token'], r1.json()['gateway_order_id']
        assert len(tok1) >= 20
        assert c.get(f'/api/v1/store/guest-checkout/{gid1}', headers={**hdr, 'X-Guest-Token': 'wrong'}).status_code == 403
        assert c.get(f'/api/v1/store/guest-checkout/{gid1}', headers={**hdr, 'X-Guest-Token': tok1}).status_code == 200

        # Price increases before payment settles -> locked_price_units still fulfills
        service.set_price(1, 90_000_000, 'price hike')
        state['paid'] = True
        paid1 = c.get(f'/api/v1/store/guest-checkout/{gid1}', headers={**hdr, 'X-Guest-Token': tok1})
        assert paid1.status_code == 200 and paid1.json()['order']['emails'] == ['g1@example.com']

        # Second guest pays after stock is drained -> 409 PAID_NEEDS_REVIEW
        state['paid'] = False
        r2 = c.post('/api/v1/store/guest-checkout', headers=hdr, json={'quantity': 1})
        gid2, tok2 = r2.json()['gateway_order_id'], r2.json()['guest_token']
        service.delete_email(1, service.list_emails(status='available')[0]['id'], 'drain stock')
        state['paid'] = True
        paid2 = c.get(f'/api/v1/store/guest-checkout/{gid2}', headers={**hdr, 'X-Guest-Token': tok2})
        assert paid2.status_code == 409 and paid2.json()['status'] == 'PAID_NEEDS_REVIEW'
    finally:
        engine.dispose()


def test_h3_h5_rate_limiting_lru_eviction_and_per_email_throttle():
    engine, service = _make_service()
    try:
        auth = SimpleNamespace(login=lambda e, p: (_ for _ in ()).throw(ValueError('bad')), verify=lambda t: 'admin-sub')
        c = _make_client(service, lambda req: httpx.Response(200, json={'success': True}), auth_client=auth)
        hdr = {'X-Store-API-Key': 'store-secret-key-1234'}

        # Store API is rate-limited
        for _ in range(30):
            r = c.post('/api/v1/store/guest-checkout', headers=hdr, json={'quantity': 0})
            assert r.status_code == 400
        assert c.post('/api/v1/store/guest-checkout', headers=hdr, json={'quantity': 0}).status_code == 429

        # Webhook is rate-limited
        for _ in range(120):
            assert c.post('/webhooks/payment-paid', json={}).status_code == 401
        assert c.post('/webhooks/payment-paid', json={}).status_code == 429

        # LRU eviction prevents global lockout at 5000 buckets
        store = c.app.state.limits['store']
        now = time.time()
        for i in range(5005):
            store[('store-read', f'10.0.{i // 256}.{i % 256}')] = (now + 60, 1)
        assert c.get('/api/v1/store/catalog', headers=hdr).status_code == 200
        assert len(store) <= 5000
    finally:
        engine.dispose()


def test_h5_per_email_login_throttle_and_l1_revoked_login_csrf_and_l5_cookie_ttl():
    engine, service = _make_service()
    try:
        revoked = {'flag': False}

        class ToggleAuth:
            def login(self, email, password):
                if password != 'correct':
                    raise ValueError('bad')
                return 'tok', 'admin-sub'

            def verify(self, token):
                if revoked['flag']:
                    raise RuntimeError('revoked')
                return 'admin-sub'

        c = _make_client(service, auth_client=ToggleAuth())
        anon = c.get('/login')
        assert 'max-age=600' in anon.headers['set-cookie'].lower()
        csrf_tok = re.search(r'name="csrf" value="([^"]+)"', anon.text).group(1)

        ok = c.post('/login', data={'csrf': csrf_tok, 'email': 'admin@example.org', 'password': 'correct'}, follow_redirects=False)
        assert ok.status_code == 303
        assert 'max-age=1800' in ok.headers['set-cookie'].lower()

        # Upstream revocation on GET /login renders 401 with fresh non-empty CSRF
        revoked['flag'] = True
        r401 = c.get('/login')
        assert r401.status_code == 401
        fresh_csrf = re.search(r'name="csrf" value="([^"]+)"', r401.text).group(1)
        assert len(fresh_csrf) >= 16

        # Per-email throttle blocks repeated attempts even when IP key differs
        c.app.state.limits['public'][('login-email', 'target@example.org')] = (time.time() + 300, 5)
        blocked = c.post('/login', data={'csrf': fresh_csrf, 'email': 'TARGET@example.org', 'password': 'wrong'})
        assert blocked.status_code == 429
    finally:
        engine.dispose()


def test_h4_sessions_thread_safety():
    engine, service = _make_service()
    try:
        c = _make_client(service)
        errors = []

        def worker():
            try:
                for _ in range(25):
                    r = c.get('/login')
                    assert r.status_code in (200, 429)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == []
    finally:
        engine.dispose()


def test_h6_dashboard_and_bulk_preview_use_bounded_service_queries():
    engine, service = _make_service()
    try:
        service.import_emails(1, 'a@example.com\nb@example.com')
        feeds_spy = Mock(wraps=service.dashboard_feeds)
        by_ids_spy = Mock(wraps=service.list_available_emails_by_ids)
        service.dashboard_feeds = feeds_spy
        service.list_available_emails_by_ids = by_ids_spy
        auth = SimpleNamespace(login=lambda e, p: ('tok', 'admin-sub'), verify=lambda t: 'admin-sub')
        c = _make_client(service, auth_client=auth)
        tok = re.search(r'name="csrf" value="([^"]+)"', c.get('/login').text).group(1)
        assert c.post('/login', data={'csrf': tok, 'email': 'a@b.c', 'password': 'ok'}).status_code == 200
        feeds_spy.assert_called()

        inv_tok = re.search(r'name="csrf" value="([^"]+)"', c.get('/inventory?q=a%26b').text).group(1)
        eid = service.list_emails(status='available')[0]['id']
        res = c.post('/inventory/bulk-preview', data={'csrf': inv_tok, 'email_id': [str(eid)]})
        assert res.status_code == 200
        by_ids_spy.assert_called_once_with([eid])

        # L1: q is URL-encoded in admin tab links
        users_html = c.get('/users?q=a%26b%23c').text
        assert 'q=a%26b%23c' in users_html
        inv_html = c.get('/inventory?q=a%26b%23c').text
        assert 'q=a%26b%23c' in inv_html
    finally:
        engine.dispose()


def test_m8_m9_l2_lifespan_closes_clients_and_security_middleware_hardening(monkeypatch):
    engine, service = _make_service()
    try:
        closed = []
        gw = SimpleNamespace(close=lambda: closed.append('gateway'))
        auth = SimpleNamespace(login=lambda e, p: ('tok', 'admin-sub'), verify=lambda t: 'admin-sub', close=lambda: closed.append('auth'))
        app = create_app(service, _make_settings(), auth_client=auth, gateway=gw)

        with TestClient(app, base_url='https://testserver') as c:
            r413 = c.post('/api/v1/store/users/sync', content=b'x' * 300_001, headers={'X-Store-API-Key': 'store-secret-key-1234'})
            assert r413.status_code == 413
            assert r413.json()['ok'] is False
            assert r413.headers['x-content-type-options'] == 'nosniff'
            assert 'max-age=31536000' in r413.headers['strict-transport-security']
            assert "object-src 'none'" in r413.headers['content-security-policy']

            r_cl = c.post('/webhooks/payment-paid', content=b'{}', headers={'Content-Length': '500000'})
            assert r_cl.status_code == 413
            assert r_cl.json()['ok'] is False
            assert r_cl.headers['x-frame-options'] == 'DENY'

        assert 'gateway' in closed and 'auth' in closed

        # SupabaseAuth reuses a single client and ignores Set-Cookie
        clients = []
        real_client = httpx.Client

        def fake_client(**kw):
            inst = real_client(transport=httpx.MockTransport(lambda req: httpx.Response(
                200, json={'access_token': 't', 'user': {'id': 's'}, 'id': 's'},
                headers={'Set-Cookie': 'leaked=1; Path=/'},
            )), **kw)
            clients.append(inst)
            return inst

        monkeypatch.setattr('team_mail_bot.admin_web.httpx.Client', fake_client)
        sa = SupabaseAuth(SimpleNamespace(supabase_url='https://example.supabase.co', supabase_publishable_key='k'))
        sa.login('a@b.c', 'pw')
        sa.verify('t')
        assert len(clients) == 1
        assert len(clients[0].cookies) == 0
        sa.close()
    finally:
        engine.dispose()


def test_m9_client_disconnect_returns_400_without_500():
    import asyncio
    engine, service = _make_service()
    try:
        app = create_app(service, _make_settings())

        async def _call():
            responses = []

            async def receive():
                raise ClientDisconnect()

            async def send(msg):
                responses.append(msg)

            scope = {
                'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1',
                'method': 'POST', 'scheme': 'https', 'path': '/api/v1/store/users/sync',
                'raw_path': b'/api/v1/store/users/sync', 'query_string': b'',
                'headers': [(b'host', b'testserver')], 'client': ('127.0.0.1', 12345),
                'server': ('testserver', 443),
            }
            await app(scope, receive, send)
            return responses

        msgs = asyncio.run(_call())
        start = next(m for m in msgs if m['type'] == 'http.response.start')
        assert start['status'] == 400
    finally:
        engine.dispose()


def test_m10_logging_redaction_and_config_validation():
    settings = Settings.from_env({
        'SLIPOK_BRANCH_ID': 'branch-secret-42',
        'BANK_ACCOUNT_NAME': 'Mr Secret Owner',
        'BANK_ACCOUNT_NUMBER': '123-456789-0',
        'SESSION_SECRET': '  ' + 's' * 32 + '  ',
    })
    assert settings.session_secret == 's' * 32

    fmt = RedactingFormatter(settings)
    rec = logging.LogRecord(
        'test', logging.ERROR, 'f.py', 1,
        'branch-secret-42 Mr Secret Owner 123-456789-0 Authorization: Bearer eyJhbGciOi.secret.jwt Cookie: admin_session=tok123456; other=1',
        (), None,
    )
    out = fmt.format(rec)
    for secret in ('branch-secret-42', 'Mr Secret Owner', '123-456789-0', 'eyJhbGciOi.secret.jwt', 'tok123456'):
        assert secret not in out

    for bad_env in (
        {'ALLOWED_HOSTS': '*'},
        {'ALLOWED_HOSTS': 'admin.example.com, *'},
        {'PUBLIC_BASE_URL': 'https://'},
        {'PAYMENT_GATEWAY_URL': 'https://'},
        {'PORT': '0'},
        {'PORT': '70000'},
    ):
        with pytest.raises(ValueError):
            Settings.from_env(bad_env)

    base_web = {
        'DATABASE_URL': 'postgresql+psycopg://u:p@db.example/db',
        'SUPABASE_URL': 'https://proj.supabase.co',
        'SUPABASE_PUBLISHABLE_KEY': 'pub-key',
        'WEB_ADMIN_SUBJECTS': 'admin-1',
        'SESSION_SECRET': 'x' * 32,
    }
    Settings.from_env(base_web).validate('web')

    for bad_web in (
        {**base_web, 'SESSION_SECRET': ' ' * 40},
        {**base_web, 'PAYMENT_GATEWAY_URL': 'https://gw.example'},
        {**base_web, 'PAYMENT_GATEWAY_API_KEY': 'secret-only'},
        {**base_web, 'STORE_API_KEY': 'short'},
        {**base_web, 'PAYMENT_GATEWAY_WEBHOOK_SECRET': 'short'},
        {**base_web, 'SUPABASE_URL': 'https://'},
    ):
        with pytest.raises(ValueError):
            Settings.from_env(bad_web).validate('web')


def test_m14_l2_l4_deploy_and_pyproject_hardening():
    pyproject = (REPO_ROOT / 'pyproject.toml').read_text(encoding='utf-8')
    assert 'itsdangerous' not in pyproject

    nginx = (REPO_ROOT / 'deploy/nginx.conf').read_text(encoding='utf-8')
    assert 'Strict-Transport-Security' in nginx
    assert 'proxy_http_version 1.1' in nginx
    assert 'client_max_body_size 300k' in nginx
    assert 'Referrer-Policy same-origin' not in nginx
    assert 'default_server' in nginx

    dockerfile = (REPO_ROOT / 'deploy/Dockerfile').read_text(encoding='utf-8')
    assert '--no-deps' in dockerfile
    assert 'HEALTHCHECK' in dockerfile

    compose = (REPO_ROOT / 'deploy/compose.yaml').read_text(encoding='utf-8')
    assert 'mem_limit: 512m' in compose

    run_sh = (REPO_ROOT / 'deploy/run-screen-service.sh').read_text(encoding='utf-8')
    assert 'screen -wipe' in run_sh

    unit = (REPO_ROOT / 'deploy/team-mail@.service').read_text(encoding='utf-8')
    assert 'RestartPreventExitStatus=2 64' in unit
    assert 'UMask=0027' in unit

    logrotate = (REPO_ROOT / 'deploy/team-mail-logrotate').read_text(encoding='utf-8')
    assert 'create 0640 team-mail team-mail' in logrotate
