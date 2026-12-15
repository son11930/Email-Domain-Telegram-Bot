import asyncio
import json
import logging
import re
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from team_mail_bot.admin_web import create_app
from team_mail_bot.config import Settings
from team_mail_bot.core import UNITS, AppService
from team_mail_bot.logging_utils import RedactingFormatter
from team_mail_bot.models import Base
from team_mail_bot.payment_gateway import GatewayPaymentPoller, PaymentGatewayClient
from team_mail_bot.telegram_bot import TelegramController


def _make_service():
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    return engine, AppService(factory)


def _make_msg(user_id=101, text=''):
    return SimpleNamespace(
        from_user=SimpleNamespace(id=user_id, full_name=f'User {user_id}'),
        chat=SimpleNamespace(type='private'),
        text=text,
        answer=AsyncMock(),
        answer_photo=AsyncMock(),
    )


def _make_state(current=None):
    return SimpleNamespace(
        clear=AsyncMock(),
        set_state=AsyncMock(),
        get_data=AsyncMock(return_value={}),
        get_state=AsyncMock(return_value=current),
        update_data=AsyncMock(),
    )


def _make_store_client(service, handler, *, extra_settings=None, auth_client=None):
    gw = PaymentGatewayClient(
        'http://127.0.0.1:3000/api/v1',
        'TEAM_MAIL:raw-secret-123',
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    base = {
        'supabase_url': 'https://example.supabase.co',
        'supabase_publishable_key': 'public',
        'web_admin_subjects': frozenset({'admin-sub'}),
        'public_base_url': 'https://testserver',
        'owner_id': 1,
        'session_secret': 'a' * 40,
        'allowed_hosts': ('testserver',),
        'store_api_key': 'store-secret-xyz',
        'max_order_quantity': 100,
        'payment_gateway_configured': True,
        'payment_gateway_webhook_secret': 'whsec-guest-123',
    }
    if extra_settings:
        base.update(extra_settings)
    app = create_app(service, SimpleNamespace(**base), auth_client=auth_client, gateway=gw)
    return TestClient(app, base_url='https://testserver')


def test_gateway_client_strips_prefix_and_enforces_credit_topup_whole_baht():
    seen = []

    def handler(request):
        seen.append((request.headers.get('x-api-key'), json.loads(request.content.decode('utf-8'))))
        return httpx.Response(201, json={
            'success': True,
            'data': {'order': {'id': 'gw-1', 'order_ref': 'REF-1', 'uniqueAmountBaht': '150.00'}},
        })

    gw_prefixed = PaymentGatewayClient(
        'http://127.0.0.1:3000/api/v1', 'TEAM_MAIL:raw-secret-123',
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    gw_prefixed.create_order(
        user_id=101, amount_baht=150, customer_ip='203.0.113.5',
        max_discount_baht=0, max_surcharge_baht=10,
    )
    gw_plain = PaymentGatewayClient(
        'http://127.0.0.1:3000/api/v1', 'plain-secret-456',
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    gw_plain.create_order(user_id=102, amount_baht=Decimal('200.00'))

    assert seen[0][0] == 'raw-secret-123'
    assert seen[0][1]['orderType'] == 'CREDIT_TOPUP'
    assert type(seen[0][1]['amountBaht']) is int and seen[0][1]['amountBaht'] == 150
    assert seen[0][1]['customerIp'] == '203.0.113.5'
    assert seen[0][1]['maxDiscountBaht'] == 0
    assert seen[0][1]['maxSurchargeBaht'] == 10
    assert seen[1][0] == 'plain-secret-456'
    assert type(seen[1][1]['amountBaht']) is int and seen[1][1]['amountBaht'] == 200

    with pytest.raises(ValueError):
        gw_prefixed.create_order(user_id=101, amount_baht=100.5)
    with pytest.raises(ValueError):
        gw_prefixed.create_order(user_id=101, amount_baht=Decimal('100.50'))


def test_gateway_client_cancel_order_calls_cancel_endpoint():
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path, request.headers.get('x-api-key')))
        return httpx.Response(200, json={'success': True, 'data': {'order': {'id': 'gw-c1', 'status': 'CANCELLED'}}})

    gw = PaymentGatewayClient(
        'http://127.0.0.1:3000/api/v1', 'TEAM_MAIL:cancel-key',
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    result = gw.cancel_order('gw-c1')
    assert result['status'] == 'CANCELLED'
    assert seen == [('POST', '/api/v1/orders/gw-c1/cancel', 'cancel-key')]


def test_gateway_poller_isolates_per_order_failures():
    engine, service = _make_service()
    try:
        service.ensure_user(101, 'Buyer', platform='telegram')
        exp = datetime.now(UTC) + timedelta(minutes=10)
        service.create_gateway_topup(
            101, gateway_order_id='gw-fail-1', order_ref='REF-FAIL-1',
            payment_method='BANK_TRANSFER', currency='THB', amount_satang=10000,
            credited_units=2 * UNITS, expires_at=exp,
        )
        service.create_gateway_topup(
            101, gateway_order_id='gw-ok-2', order_ref='REF-OK-2',
            payment_method='BANK_TRANSFER', currency='THB', amount_satang=20000,
            credited_units=5 * UNITS, expires_at=exp,
        )

        def handler(request):
            if request.url.path.endswith('/gw-fail-1/status'):
                return httpx.Response(502, json={'success': False, 'error': 'upstream error'})
            return httpx.Response(200, json={
                'success': True,
                'data': {'order': {'id': 'gw-ok-2', 'order_ref': 'REF-OK-2', 'status': 'PAID'}},
            })

        gw = PaymentGatewayClient(
            'http://127.0.0.1:3000/api/v1', 'raw-key',
            client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        assert GatewayPaymentPoller(gw, service).poll_once() == 1
        assert service.get_user(101)['balance_units'] == 5 * UNITS
    finally:
        engine.dispose()


def test_telegram_gw_bank_rejects_fractional_and_accepts_whole_baht():
    engine, service = _make_service()
    seen = []
    try:
        service.ensure_user(101, 'TG User', platform='telegram')

        def handler(request):
            body = json.loads(request.content.decode('utf-8'))
            seen.append(body)
            return httpx.Response(201, json={
                'success': True,
                'data': {'order': {
                    'id': 'gw-tg-whole', 'order_ref': body['orderRef'],
                    'uniqueAmountBaht': '100.00',
                    'expires_at': (datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
                }},
            })

        gw = PaymentGatewayClient(
            'http://127.0.0.1:3000/api/v1', 'TEAM_MAIL:raw-secret',
            client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        cfg = SimpleNamespace(owner_id=999, admin_ids=frozenset({999}), max_order_quantity=100, payment_gateway_configured=True)
        ctrl = TelegramController(service, cfg, gateway=gw)

        bad_msg = _make_msg(101, text='100.50')
        asyncio.run(ctrl.message(bad_msg, _make_state('gw_bank_amount')))
        assert seen == []
        assert 'จำนวนเต็มบาท' in bad_msg.answer.await_args.args[0]

        ok_msg = _make_msg(101, text='100.00')
        asyncio.run(ctrl.message(ok_msg, _make_state('gw_bank_amount')))
        assert len(seen) == 1
        assert seen[0]['orderType'] == 'CREDIT_TOPUP'
        assert type(seen[0]['amountBaht']) is int and seen[0]['amountBaht'] == 100
    finally:
        engine.dispose()


def test_telegram_gw_cancel_enforces_ownership_and_calls_gateway():
    engine, service = _make_service()
    cancelled = []
    try:
        service.ensure_user(101, 'Owner', platform='telegram')
        service.ensure_user(202, 'Other', platform='telegram')
        service.create_gateway_topup(
            101, gateway_order_id='gw-own-1', order_ref='TG-101-OWN1',
            payment_method='BANK_TRANSFER', currency='THB', amount_satang=15000,
            credited_units=4 * UNITS, expires_at=datetime.now(UTC) + timedelta(minutes=10),
        )

        def handler(request):
            cancelled.append((request.method, request.url.path))
            return httpx.Response(200, json={'success': True, 'data': {'order': {'id': 'gw-own-1', 'status': 'CANCELLED'}}})

        gw = PaymentGatewayClient(
            'http://127.0.0.1:3000/api/v1', 'TEAM_MAIL:raw-secret',
            client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        cfg = SimpleNamespace(owner_id=999, admin_ids=frozenset({999}), max_order_quantity=100, payment_gateway_configured=True)
        ctrl = TelegramController(service, cfg, gateway=gw)

        other_msg = _make_msg(202)
        asyncio.run(ctrl.callback(SimpleNamespace(from_user=other_msg.from_user, message=other_msg, data='gwcancel:gw-own-1', answer=AsyncMock()), _make_state()))
        assert cancelled == []
        assert service.get_gateway_topup('gw-own-1')['status'] == 'pending'

        asyncio.run(ctrl.callback(SimpleNamespace(from_user=other_msg.from_user, message=other_msg, data='gwcheck:gw-own-1', answer=AsyncMock()), _make_state()))
        assert cancelled == []

        owner_msg = _make_msg(101)
        asyncio.run(ctrl.callback(SimpleNamespace(from_user=owner_msg.from_user, message=owner_msg, data='gwcancel:gw-own-1', answer=AsyncMock()), _make_state()))
        assert cancelled == [('POST', '/api/v1/orders/gw-own-1/cancel')]
        assert service.get_gateway_topup('gw-own-1')['status'] == 'cancelled'
    finally:
        engine.dispose()


def test_telegram_gw_cancel_credits_if_gateway_already_paid():
    engine, service = _make_service()
    try:
        service.ensure_user(101, 'Owner', platform='telegram')
        service.create_gateway_topup(
            101, gateway_order_id='gw-race-1', order_ref='TG-101-RACE1',
            payment_method='BANK_TRANSFER', currency='THB', amount_satang=15000,
            credited_units=4 * UNITS, expires_at=datetime.now(UTC) + timedelta(minutes=10),
        )

        def handler(request):
            if request.url.path.endswith('/cancel'):
                return httpx.Response(404, json={'success': False, 'error': 'not pending'})
            return httpx.Response(200, json={
                'success': True,
                'data': {'order': {'id': 'gw-race-1', 'order_ref': 'TG-101-RACE1', 'status': 'PAID'}},
            })

        gw = PaymentGatewayClient(
            'http://127.0.0.1:3000/api/v1', 'raw-secret',
            client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        cfg = SimpleNamespace(owner_id=999, admin_ids=frozenset({999}), max_order_quantity=100, payment_gateway_configured=True)
        ctrl = TelegramController(service, cfg, gateway=gw)

        msg = _make_msg(101)
        cb = SimpleNamespace(from_user=msg.from_user, message=msg, data='gwcancel:gw-race-1', answer=AsyncMock())
        asyncio.run(ctrl.callback(cb, _make_state()))
        assert service.get_gateway_topup('gw-race-1')['status'] == 'paid'
        assert service.get_user(101)['balance_units'] == 4 * UNITS
    finally:
        engine.dispose()


def test_store_topup_rejects_fractional_and_forwards_credit_topup_and_ip():
    engine, service = _make_service()
    seen = []
    try:
        def handler(request):
            seen.append(json.loads(request.content.decode('utf-8')))
            return httpx.Response(201, json={
                'success': True,
                'data': {'order': {
                    'id': 'gw-store-1', 'order_ref': 'WEB-555-ABCD',
                    'uniqueAmountBaht': '100.00',
                    'expires_at': (datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
                }},
            })

        c = _make_store_client(service, handler)
        headers = {'X-Store-API-Key': 'store-secret-xyz', 'X-Customer-IP': '203.0.113.9'}
        bad = c.post('/api/v1/store/topups', headers=headers, json={'user_id': 555, 'amount_baht': 99.5})
        assert bad.status_code == 400
        assert seen == []

        ok = c.post('/api/v1/store/topups', headers=headers, json={'user_id': 555, 'amount_baht': 100})
        assert ok.status_code == 201
        assert seen[0]['orderType'] == 'CREDIT_TOPUP'
        assert type(seen[0]['amountBaht']) is int and seen[0]['amountBaht'] == 100
        assert seen[0]['customerIp'] == '203.0.113.9'
    finally:
        engine.dispose()


def test_guest_checkout_uses_credit_topup_ip_and_webhook_allocates_immediately():
    engine, service = _make_service()
    seen = []
    try:
        service.import_emails(1, 'g1@example.com\ng2@example.com\ng3@example.com\ng4@example.com')

        def handler(request):
            if request.method == 'POST' and request.url.path == '/api/v1/orders':
                body = json.loads(request.content.decode('utf-8'))
                seen.append(body)
                return httpx.Response(201, json={
                    'success': True,
                    'data': {'order': {
                        'id': 'gw-guest-wh', 'order_ref': body['orderRef'],
                        'uniqueAmountBaht': '22.00',
                        'expires_at': (datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
                    }},
                })
            return httpx.Response(200, json={
                'success': True,
                'data': {'order': {'id': 'gw-guest-wh', 'order_ref': seen[0]['orderRef'], 'status': 'PAID'}},
            })

        c = _make_store_client(service, handler)
        headers = {'X-Store-API-Key': 'store-secret-xyz'}
        res = c.post('/api/v1/store/guest-checkout', headers=headers, json={'quantity': 2, 'customer_ip': '198.51.100.7'})
        assert res.status_code == 201
        assert seen[0]['orderType'] == 'CREDIT_TOPUP'
        assert seen[0]['customerIp'] == '198.51.100.7'
        assert service.get_stock() == 4

        wh = c.post(
            '/webhooks/payment-paid',
            headers={'X-Webhook-Secret': 'whsec-guest-123'},
            json={'event': 'order.paid', 'order': {'id': 'gw-guest-wh', 'order_ref': seen[0]['orderRef']}},
        )
        assert wh.status_code == 200
        assert service.get_stock() == 2

        polled = c.get('/api/v1/store/guest-checkout/gw-guest-wh', headers=headers)
        assert polled.status_code == 200
        assert polled.json()['order']['emails'] == ['g1@example.com', 'g2@example.com']
        assert service.get_stock() == 2
    finally:
        engine.dispose()


def test_loopback_allowed_hosts_and_log_redaction():
    settings = Settings.from_env({
        'PUBLIC_BASE_URL': 'https://admin.example.com',
        'ALLOWED_HOSTS': 'admin.example.com',
        'PAYMENT_GATEWAY_API_KEY': 'TEAM_MAIL:gw-raw-secret-999',
        'PAYMENT_GATEWAY_WEBHOOK_SECRET': 'wh-secret-999',
        'STORE_API_KEY': 'store-secret-888',
        'SLIPOK_API_KEY': 'slipok-secret-777',
        'SESSION_SECRET': 'x' * 40,
    })
    assert '127.0.0.1' in settings.allowed_hosts
    assert 'localhost' in settings.allowed_hosts

    engine, service = _make_service()
    try:
        app = create_app(service, settings)
        local_client = TestClient(app, base_url='http://127.0.0.1')
        assert local_client.post('/webhooks/payment-paid', json={}).status_code == 401
        evil_client = TestClient(app, base_url='http://attacker.example')
        assert evil_client.post('/webhooks/payment-paid', json={}).status_code == 400
    finally:
        engine.dispose()

    formatter = RedactingFormatter(settings)
    rec = logging.LogRecord(
        'test', logging.ERROR, 'f.py', 1,
        'leaks: TEAM_MAIL:gw-raw-secret-999 gw-raw-secret-999 wh-secret-999 store-secret-888 slipok-secret-777',
        (), None,
    )
    rendered = formatter.format(rec)
    for secret in ('gw-raw-secret-999', 'wh-secret-999', 'store-secret-888', 'slipok-secret-777'):
        assert secret not in rendered


def test_sales_report_and_dashboard_chart_include_gateway_topups():
    engine, service = _make_service()
    try:
        service.ensure_user(101, 'Buyer', platform='telegram')
        paid_at = datetime(2026, 12, 15, 6, 0, tzinfo=UTC)
        exp = paid_at + timedelta(minutes=10)
        service.create_gateway_topup(
            101, gateway_order_id='gw-rep-thb', order_ref='TG-101-THB',
            payment_method='BANK_TRANSFER', currency='THB', amount_satang=10000,
            credited_units=3 * UNITS, expires_at=exp,
        )
        service.complete_gateway_topup('gw-rep-thb', paid_at=paid_at)
        service.create_gateway_topup(
            101, gateway_order_id='gw-rep-usdt', order_ref='TG-101-USDT',
            payment_method='USDT_BEP20', currency='USDT', amount_units=5 * UNITS,
            credited_units=5 * UNITS, expires_at=exp,
        )
        service.complete_gateway_topup('gw-rep-usdt', paid_at=paid_at)

        day = date(2026, 12, 15)
        report = service.sales_report(day, day)
        assert report['totals']['bank_received_satang'] == 10000
        assert report['totals']['bank_credits_units'] == 3 * UNITS
        assert report['totals']['binance_received_units'] == 5 * UNITS
        assert report['totals']['binance_credits_units'] == 5 * UNITS
        assert report['daily'][0]['bank_received_satang'] == 10000
        assert report['daily'][0]['binance_received_units'] == 5 * UNITS

        auth = SimpleNamespace(
            login=lambda email, pw: ('tok', 'admin-sub'),
            verify=lambda tok: 'admin-sub',
        )
        c = _make_store_client(service, lambda req: httpx.Response(200, json={'success': True}), auth_client=auth)
        login_page = c.get('/login')
        token = re.search(r'name="csrf" value="([^"]+)"', login_page.text).group(1)
        dash = c.post('/login', data={'csrf': token, 'email': 'a@b.c', 'password': 'ok'})
        assert dash.status_code == 200
        assert '<span>คำขอโอนธนาคาร</span><strong>1 รายการ</strong>' in dash.text
        assert '<span>คำขอ Binance Pay</span><strong>1 รายการ</strong>' in dash.text
    finally:
        engine.dispose()


def test_review_h1_cancel_keeps_pending_when_gateway_still_pending():
    engine, service = _make_service()
    try:
        service.ensure_user(101, 'Owner', platform='telegram')
        service.create_gateway_topup(
            101, gateway_order_id='gw-h1', order_ref='TG-101-H1',
            payment_method='BANK_TRANSFER', currency='THB', amount_satang=15000,
            credited_units=4 * UNITS, expires_at=datetime.now(UTC) + timedelta(minutes=10),
        )

        def handler(request):
            if request.url.path.endswith('/cancel'):
                return httpx.Response(502, json={'success': False, 'error': 'gateway timeout'})
            return httpx.Response(200, json={'success': True, 'data': {'order': {'id': 'gw-h1', 'status': 'PENDING'}}})

        gw = PaymentGatewayClient(
            'http://127.0.0.1:3000/api/v1', 'raw-secret',
            client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        cfg = SimpleNamespace(owner_id=999, admin_ids=frozenset({999}), max_order_quantity=100, payment_gateway_configured=True)
        ctrl = TelegramController(service, cfg, gateway=gw)
        msg = _make_msg(101)
        cb = SimpleNamespace(from_user=msg.from_user, message=msg, data='gwcancel:gw-h1', answer=AsyncMock())
        asyncio.run(ctrl.callback(cb, _make_state()))
        assert service.get_gateway_topup('gw-h1')['status'] == 'pending'
    finally:
        engine.dispose()


def test_review_h2_409_pending_lock_and_guest_reuse_no_orphan_users():
    engine, service = _make_service()
    seen = []
    try:
        service.import_emails(1, 'r1@example.com\nr2@example.com')

        def handler(request):
            if request.method == 'GET':
                return httpx.Response(200, json={
                    'success': True,
                    'data': {'order': {'id': 'gw-guest-reuse', 'status': 'PENDING'}},
                })
            body = json.loads(request.content.decode('utf-8'))
            seen.append(body)
            if body.get('amountBaht') == 999:
                return httpx.Response(409, json={'success': False, 'error': 'active pending lock'})
            return httpx.Response(201, json={
                'success': True,
                'data': {'order': {
                    'id': 'gw-guest-reuse', 'order_ref': body['orderRef'],
                    'uniqueAmountBaht': '11.00',
                    'expires_at': (datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
                }},
            })

        c = _make_store_client(service, handler)
        headers = {'X-Store-API-Key': 'store-secret-xyz'}
        conflict = c.post('/api/v1/store/topups', headers=headers, json={'user_id': 777, 'amount_baht': 999})
        assert conflict.status_code == 409

        bad_ip = c.post('/api/v1/store/guest-checkout', headers=headers, json={'quantity': 1, 'customer_ip': 'invalid-ip!'})
        assert bad_ip.status_code == 400

        first = c.post('/api/v1/store/guest-checkout', headers=headers, json={'quantity': 1, 'customer_ip': '198.51.100.9'})
        second = c.post('/api/v1/store/guest-checkout', headers=headers, json={'quantity': 1, 'customer_ip': '198.51.100.9'})
        assert first.status_code == 201 and second.status_code == 409
        assert seen[1]['userId'] != 'guest'
        assert seen[2]['userId'] != 'guest' and seen[2]['userId'] != seen[1]['userId']
        assert len([u for u in service.list_users(platform='web') if u['id'] >= 8_000_000_000_000_000_000]) == 1

        guest_token = first.json()['guest_token']
        assert c.get('/api/v1/store/guest-checkout/gw-guest-reuse', headers={**headers, 'X-Guest-Token': 'wrong'}).status_code == 403
        assert c.get('/api/v1/store/guest-checkout/gw-guest-reuse', headers={**headers, 'X-Guest-Token': guest_token}).status_code == 200

        cfg = SimpleNamespace(owner_id=999, admin_ids=frozenset({999}), max_order_quantity=100, payment_gateway_configured=True)
        ctrl = TelegramController(service, cfg)
        msg = _make_msg(101)
        from team_mail_bot.payment_gateway import PaymentGatewayError
        asyncio.run(ctrl.report(msg, PaymentGatewayError('active pending', status_code=409)))
        assert 'รอชำระเงินค้างอยู่แล้ว' in msg.answer.await_args.args[0]
    finally:
        engine.dispose()


def test_review_m1_m2_m4_amount_mode_api_key_bounds_and_reuse_ownership():
    from team_mail_bot.core import DomainError
    from team_mail_bot.payment_gateway import normalize_gateway_api_key

    assert normalize_gateway_api_key('team_mail:secret-1', 'TEAM_MAIL') == 'secret-1'
    assert normalize_gateway_api_key('admin:secret-2', 'TEAM_MAIL') == 'secret-2'
    assert normalize_gateway_api_key('KEY1:secret-3', 'TEAM_MAIL') == 'KEY1:secret-3'

    seen = []

    def handler(request):
        seen.append(json.loads(request.content.decode('utf-8')))
        return httpx.Response(201, json={'success': True, 'data': {'order': {'id': 'gw-m4'}}})

    gw = PaymentGatewayClient(
        'http://127.0.0.1:3000/api/v1', 'raw-secret',
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    gw.create_order(user_id=101, amount_baht=100)
    assert seen[0]['amountMode'] == 'WHOLE_BAHT'
    with pytest.raises(ValueError):
        gw.create_order(user_id=101, amount_baht=100, max_discount_baht=True)
    with pytest.raises(ValueError):
        gw.create_order(user_id=101, amount_baht=100, max_surcharge_baht=25)

    engine, service = _make_service()
    try:
        service.ensure_user(101, 'U1')
        service.ensure_user(202, 'U2')
        exp = datetime.now(UTC) + timedelta(minutes=10)
        service.create_gateway_topup(
            101, gateway_order_id='gw-dup', order_ref='REF-DUP',
            payment_method='BANK_TRANSFER', currency='THB', amount_satang=10000,
            credited_units=3 * UNITS, expires_at=exp,
        )
        with pytest.raises(DomainError):
            service.create_gateway_topup(
                202, gateway_order_id='gw-dup', order_ref='REF-DUP',
                payment_method='BANK_TRANSFER', currency='THB', amount_satang=10000,
                credited_units=3 * UNITS, expires_at=exp,
            )
    finally:
        engine.dispose()
