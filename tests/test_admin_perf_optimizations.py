"""Regression tests for admin web CPU/GPU, caching, auth TTL, and SQL roundtrip optimizations."""
from __future__ import annotations

import re
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from team_mail_bot.admin_web import create_app
from team_mail_bot.core import AppService
from team_mail_bot.models import Base

STATIC_DIR = Path(__file__).resolve().parents[1] / 'src' / 'team_mail_bot' / 'static'


class _StubAuth:
    def __init__(self, *, should_fail: bool = False):
        self.should_fail = should_fail
        self.verify = Mock(side_effect=self._verify_impl)

    def login(self, email, password):
        if password != 'correct':
            raise ValueError('bad credentials')
        return 'secret-token', 'admin-sub'

    def _verify_impl(self, token):
        if self.should_fail:
            raise RuntimeError('upstream rejected token')
        return 'admin-sub'


def _make_client(auth=None):
    settings = SimpleNamespace(
        supabase_url='https://example.supabase.co',
        supabase_publishable_key='public',
        web_admin_subjects=frozenset({'admin-sub'}),
        public_base_url='https://testserver',
        owner_id=1,
        session_secret='a' * 40,
        allowed_hosts=('testserver',),
        store_api_key='store-secret-key-1234',
    )
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    service = AppService(sessionmaker(engine))
    auth_client = auth or _StubAuth()
    app = create_app(service, settings, auth_client)
    client = TestClient(app, base_url='https://testserver')
    return client, auth_client, service, engine


def _csrf(response) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', response.text).group(1)


def _login(client: TestClient) -> None:
    token = _csrf(client.get('/login'))
    resp = client.post('/login', data={'csrf': token, 'email': 'admin@example.org', 'password': 'correct'})
    assert resp.status_code == 200


@contextmanager
def _count_queries(engine):
    counter = {'count': 0}

    def _before_exec(_conn, _cursor, _statement, _parameters, _context, _executemany):
        counter['count'] += 1

    event.listen(engine, 'before_cursor_execute', _before_exec)
    try:
        yield counter
    finally:
        event.remove(engine, 'before_cursor_execute', _before_exec)


def _seed_report_data(service: AppService) -> datetime:
    now = datetime.now(UTC)
    expires = now + timedelta(hours=1)
    service.ensure_user(10, 'TgUser', platform='telegram')
    service.ensure_user(20, 'WebUser', platform='web')
    service.import_emails(1, 'a@example.org\nb@example.org\nc@example.org\nd@example.org')
    deleted_id = service.list_emails()[0]['id']
    service.delete_email(1, deleted_id, 'cleanup')
    service.adjust_credit(1, 10, target_units=500_000_000, reason='seed', request_key='seed-tg')
    service.adjust_credit(1, 20, target_units=500_000_000, reason='seed', request_key='seed-web')
    order_ok = service.purchase(20, 1, 'ord-ok', platform='web')
    assert order_ok['status'] == 'delivered'
    order_ref = service.purchase(20, 1, 'ord-ref', platform='web')
    service.refund_order(1, order_ref['id'], 'refund test', 'ref-key-1')
    service.record_payment('bin-tx-1', 100_000_000, 'USDT', now)
    service.review_payment(1, 'bin-tx-1', 10, 'match', 'rev-bin-1')
    bt = service.create_bank_topup(10, 15_000)
    service.complete_bank_topup(10, bt['id'], 'bank-ref-1', bt['expected_satang'], now + timedelta(seconds=5))
    service.create_gateway_topup(
        20, gateway_order_id='gw-thb-1', order_ref='REF-THB-1', payment_method='PROMPTPAY',
        currency='THB', credited_units=200_000_000, expires_at=expires, amount_satang=6900, platform='web',
    )
    service.complete_gateway_topup('gw-thb-1', paid_at=now + timedelta(seconds=10))
    service.create_gateway_topup(
        20, gateway_order_id='gw-usdt-1', order_ref='REF-USDT-1', payment_method='USDT_BEP20',
        currency='USDT', credited_units=300_000_000, expires_at=expires, amount_units=300_000_000, platform='web',
    )
    service.complete_gateway_topup('gw-usdt-1', paid_at=now + timedelta(seconds=15))
    return now


def test_static_assets_cached_while_dynamic_and_error_routes_stay_no_store():
    client, _auth, _service, engine = _make_client()
    try:
        for asset in ('/static/pearl.css', '/static/pearl.js', '/static/login.css', '/static/login-ocean.js'):
            resp = client.get(asset)
            assert resp.status_code == 200
            assert resp.headers['cache-control'] == 'public, max-age=3600'
            assert resp.headers['x-content-type-options'] == 'nosniff'
            assert 'content-security-policy' in resp.headers

        missing = client.get('/static/does-not-exist.js')
        assert missing.status_code == 404
        assert missing.headers['cache-control'] == 'no-store'

        login_html = client.get('/login')
        assert login_html.status_code == 200
        assert login_html.headers['cache-control'] == 'no-store'
        assert '/static/login.css?v=' in login_html.text
        assert '/static/login-ocean.js?v=' in login_html.text

        _login(client)
        dash = client.get('/')
        assert dash.status_code == 200
        assert dash.headers['cache-control'] == 'no-store'
        assert '/static/pearl.css?v=' in dash.text
        assert '/static/pearl.js?v=' in dash.text

        rep = client.get('/reports')
        assert rep.status_code == 200
        assert rep.headers['cache-control'] == 'no-store'

        head_resp = client.head('/static/pearl.js')
        assert head_resp.status_code == 200
        assert head_resp.headers['cache-control'] == 'public, max-age=3600'
        assert 'strict-transport-security' in head_resp.headers

        webhook = client.post('/webhooks/payment-paid', content=b'{}')
        assert webhook.status_code == 401
        assert webhook.headers['cache-control'] == 'no-store'

        api = client.get('/api/v1/store/catalog', headers={'X-Store-API-Key': 'store-secret-key-1234'})
        assert api.status_code == 200
        assert api.headers['cache-control'] == 'no-store'
    finally:
        engine.dispose()


def test_session_verify_ttl_caches_upstream_and_fails_closed_on_revocation(monkeypatch):
    clock = Mock(return_value=1000.0)
    monkeypatch.setattr('team_mail_bot.admin_web.time', SimpleNamespace(time=clock))
    client, auth, _service, engine = _make_client()
    try:
        _login(client)
        assert auth.verify.call_count == 1

        clock.return_value = 1010.0
        assert client.get('/reports').status_code == 200
        clock.return_value = 1080.0
        assert client.get('/users').status_code == 200
        assert client.get('/inventory').status_code == 200
        assert auth.verify.call_count == 1

        clock.return_value = 1085.0
        client.app.state.settings.web_admin_subjects = frozenset()
        revoked = client.get('/')
        assert revoked.url.path == '/login'
        assert auth.verify.call_count == 1

        client.app.state.settings.web_admin_subjects = frozenset({'admin-sub'})
        clock.return_value = 1100.0
        _login(client)
        assert auth.verify.call_count == 2

        clock.return_value = 1200.0
        assert client.get('/reports').status_code == 200
        assert auth.verify.call_count == 3

        auth.should_fail = True
        clock.return_value = 1300.0
        failed = client.get('/')
        assert failed.url.path == '/login'
        assert auth.verify.call_count == 4
    finally:
        engine.dispose()


def test_summary_dashboard_feeds_and_sales_report_reduce_sql_roundtrips():
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    service = AppService(sessionmaker(engine))
    try:
        seeded_at = _seed_report_data(service)
        day = seeded_at.astimezone(ZoneInfo('Asia/Bangkok')).date()
        with _count_queries(engine) as c_summary:
            summary = service.summary()
        assert c_summary['count'] <= 2
        assert summary['users'] == 2
        assert summary['available_emails'] == 1
        assert summary['orders'] == 2
        assert summary['successful_topups'] == 4
        assert summary['needs_review'] == 0
        assert summary['total_sales_units'] == 30_000_000
        assert summary['price_units'] == 30_000_000
        assert summary['bank_rate_satang'] == 3450

        with _count_queries(engine) as c_feeds:
            feeds = service.dashboard_feeds()
        assert c_feeds['count'] <= 8
        assert feeds['inventory'] == {'available': 1, 'allocated': 2, 'deleted': 1}
        assert feeds['provider_counts'] == {'bank_count': 2, 'binance_count': 1}
        assert len(feeds['recent_orders']) == 2
        assert len(feeds['recent_topups']) >= 3

        with _count_queries(engine) as c_report:
            report = service.sales_report(day, day)
        assert c_report['count'] <= 7
        assert report['totals']['emails_delivered'] == 2
        assert report['totals']['credits_sold_units'] == 60_000_000
        assert report['totals']['credits_refunded_sales_units'] == 30_000_000
        assert report['totals']['credits_net_units'] == 30_000_000
        assert report['totals']['binance_received_units'] == 400_000_000
        assert report['totals']['bank_received_satang'] >= 6900

        with _count_queries(engine) as c_all:
            all_report = service.sales_report(all_time=True)
        assert c_all['count'] <= 7
        assert all_report['totals'] == report['totals']
    finally:
        engine.dispose()


def test_frontend_eco_ocean_and_zero_backdrop_blur_invariants():
    for css_name in ('pearl.css', 'login.css'):
        css = (STATIC_DIR / css_name).read_text(encoding='utf-8')
        assert 'backdrop-filter' not in css, f'{css_name} must not use backdrop-filter over animated canvas'

    for js_name in ('pearl.js', 'login-ocean.js'):
        js = (STATIC_DIR / js_name).read_text(encoding='utf-8')
        assert "powerPreference: 'low-power'" in js
        assert 'visibilitychange' in js
        assert 'cancelAnimationFrame' in js
        assert 'FRAME_INTERVAL_MS' in js
        assert 'IDLE_TIMEOUT_MS' in js
        assert 'OCEAN_SCALE' in js
        assert 'webglcontextlost' in js


def test_inflight_logout_during_verify_rejects_request_without_resurrecting_session(monkeypatch):
    clock = Mock(return_value=1000.0)
    monkeypatch.setattr('team_mail_bot.admin_web.time', SimpleNamespace(time=clock))
    client, auth, _service, engine = _make_client()
    try:
        _login(client)
        clock.return_value = 1200.0

        def _verify_and_evict(_token):
            client.app.state.sessions.clear()
            return 'admin-sub'

        auth.verify.side_effect = _verify_and_evict
        resp = client.get('/users')
        assert resp.url.path == '/login'
        assert not any(s.subject for s in client.app.state.sessions.values())
    finally:
        engine.dispose()
