from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from team_mail_bot.admin_web import create_app
from team_mail_bot.config import Settings
from team_mail_bot.core import UNITS, AppService
from team_mail_bot.db import init_db
from team_mail_bot.models import Base, Outbox
from team_mail_bot.payment_gateway import GatewayPaymentPoller, PaymentGatewayClient
from team_mail_bot.workers import discord_user


def _make_service():
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    return engine, AppService(factory)


def test_discord_user_purchase_skips_telegram_outbox_and_marks_delivered():
    engine, service = _make_service()
    try:
        user = service.ensure_user(987654321012345678, 'Discord Buyer', platform='discord')
        assert user['platform'] == 'discord'
        service.adjust_credit(1, 987654321012345678, target_units=100_000_000, reason='topup', request_key='k1')
        service.import_emails(1, 'dc1@example.com\ndc2@example.com')

        order = service.purchase(987654321012345678, 2, 'dc:1')
        assert order['platform'] == 'discord'
        assert order['status'] == 'delivered'
        assert order['emails'] == ['dc1@example.com', 'dc2@example.com']

        with service.factory() as session:
            topics = [row.topic for row in session.query(Outbox).all()]
        assert 'telegram_order' not in topics
        assert 'discord_order' in topics
    finally:
        engine.dispose()


def test_telegram_user_purchase_still_uses_telegram_outbox():
    engine, service = _make_service()
    try:
        user = service.ensure_user(12345678, 'TG Buyer')
        assert user['platform'] == 'telegram'
        service.adjust_credit(1, 12345678, target_units=100_000_000, reason='topup', request_key='k2')
        service.import_emails(1, 'tg1@example.com')

        order = service.purchase(12345678, 1, 'tg:1')
        assert order['platform'] == 'telegram'
        assert order['status'] == 'pending'

        with service.factory() as session:
            topics = [row.topic for row in session.query(Outbox).all()]
        assert 'telegram_order' in topics
    finally:
        engine.dispose()


def test_gateway_topup_lifecycle_and_poller():
    engine, service = _make_service()
    try:
        service.ensure_user(987654321012345678, 'Discord Buyer', platform='discord')
        created = service.create_gateway_topup(
            987654321012345678,
            gateway_order_id='gw-uuid-1',
            order_ref='TEAM_MAIL-001',
            payment_method='BANK_TRANSFER',
            currency='THB',
            amount_satang=34500,
            credited_units=10 * UNITS,
            expires_at=datetime.now(UTC) + timedelta(minutes=15),
        )
        assert created['status'] == 'pending'

        def handler(request):
            if request.url.path == '/api/v1/orders/gw-uuid-1/status':
                assert request.headers['x-api-key'] == 'gw-secret'
                return httpx.Response(200, json={
                    'success': True,
                    'data': {'order': {'id': 'gw-uuid-1', 'order_ref': 'TEAM_MAIL-001', 'status': 'PAID', 'paid_at': '2026-12-15T14:00:00Z'}},
                })
            raise AssertionError(f'Unexpected path: {request.url.path}')

        http_client = httpx.Client(transport=httpx.MockTransport(handler))
        gw = PaymentGatewayClient('http://127.0.0.1:3000/api/v1', 'gw-secret', client=http_client)
        poller = GatewayPaymentPoller(gw, service)

        assert poller.poll_once() == 1
        # Second poll has no pending rows and complete_gateway_topup is idempotent
        assert poller.poll_once() == 0
        replay = service.complete_gateway_topup('gw-uuid-1')
        assert replay['balance_units'] == 10 * UNITS
        assert service.get_user(987654321012345678)['balance_units'] == 10 * UNITS

        with service.factory() as session:
            topics = [row.topic for row in session.query(Outbox).all()]
        assert 'telegram_topup' not in topics
        assert 'discord_topup' in topics
    finally:
        engine.dispose()


def test_worker_validates_with_payment_gateway_without_binance():
    settings = Settings.from_env({
        'DATABASE_URL': 'postgresql+psycopg://user:pass@db.example/db',
        'TELEGRAM_BOT_TOKEN': 'tg-token',
        'DISCORD_TOPUP_WEBHOOK_URL': 'https://discord.com/api/webhooks/1/a',
        'DISCORD_ORDER_WEBHOOK_URL': 'https://discord.com/api/webhooks/2/b',
        'PAYMENT_GATEWAY_URL': 'http://127.0.0.1:3000/api/v1',
        'PAYMENT_GATEWAY_API_KEY': 'TEAM_MAIL:secret',
    })
    settings.validate('worker')
    assert settings.payment_gateway_configured
    assert not settings.binance_configured


def test_payment_paid_webhook_endpoint():
    engine, service = _make_service()
    try:
        service.ensure_user(987654321012345678, 'Discord Buyer', platform='discord')
        service.create_gateway_topup(
            987654321012345678,
            gateway_order_id='gw-uuid-2',
            order_ref='TEAM_MAIL-002',
            payment_method='BANK_TRANSFER',
            currency='THB',
            amount_satang=3450,
            credited_units=1 * UNITS,
            expires_at=datetime.now(UTC) + timedelta(minutes=15),
        )
        settings = SimpleNamespace(
            supabase_url='https://example.supabase.co',
            supabase_publishable_key='public',
            web_admin_subjects=frozenset({'admin-sub'}),
            public_base_url='https://testserver',
            owner_id=1,
            session_secret='a' * 40,
            allowed_hosts=('testserver',),
            payment_gateway_webhook_secret='whsec-test-123',
        )
        c = TestClient(create_app(service, settings), base_url='https://testserver')

        bad = c.post('/webhooks/payment-paid', json={'event': 'order.paid', 'order': {'id': 'gw-uuid-2'}})
        assert bad.status_code == 401

        ok = c.post(
            '/webhooks/payment-paid',
            headers={'X-Webhook-Secret': 'whsec-test-123'},
            json={'event': 'order.paid', 'order': {'id': 'gw-uuid-2', 'order_ref': 'TEAM_MAIL-002'}},
        )
        assert ok.status_code == 200
        assert ok.json()['ok'] is True
        assert service.get_user(987654321012345678)['balance_units'] == 1 * UNITS
    finally:
        engine.dispose()


def test_init_db_adds_platform_and_gateway_table():
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    factory = sessionmaker(engine, expire_on_commit=False)
    init_db(factory)
    engine.dispose()


def test_discord_user_formatter_includes_platform_prefix():
    assert discord_user({'user_id': 42, 'user_name': 'Alice', 'platform': 'discord'}) == '[Discord] Alice (ID 42)'
    assert discord_user({'user_id': 42, 'user_name': 'Bob', 'platform': 'telegram'}) == '[Telegram] Bob (ID 42)'


def test_telegram_bot_gateway_topup_and_status_check():
    import asyncio
    import base64
    from unittest.mock import AsyncMock

    from team_mail_bot.telegram_bot import TelegramController

    engine, service = _make_service()
    try:
        service.ensure_user(101, 'TG User', platform='telegram')

        def handler(request):
            if request.method == 'POST' and request.url.path == '/api/v1/orders':
                import json as _json
                body = _json.loads(request.content.decode('utf-8'))
                if body['paymentMethod'] == 'BANK_TRANSFER':
                    png_b64 = base64.b64encode(b'\x89PNG\r\n\x1a\nfakepng').decode()
                    return httpx.Response(201, json={
                        'success': True,
                        'data': {'order': {
                            'id': 'gw-tg-1', 'order_ref': body['orderRef'],
                            'uniqueAmountBaht': '300.42',
                            'expires_at': (datetime.now(UTC) + timedelta(minutes=15)).isoformat(),
                            'qrDataUrl': f'data:image/png;base64,{png_b64}',
                        }},
                    })
                return httpx.Response(201, json={
                    'success': True,
                    'data': {'order': {
                        'id': 'gw-tg-2', 'order_ref': body['orderRef'],
                        'uniqueAmountUsdt': '10.0123',
                        'walletAddress': '0xABCDEF123456',
                        'expires_at': (datetime.now(UTC) + timedelta(minutes=15)).isoformat(),
                    }},
                })
            if request.method == 'GET' and request.url.path == '/api/v1/orders/gw-tg-1/status':
                return httpx.Response(200, json={
                    'success': True,
                    'data': {'order': {'id': 'gw-tg-1', 'order_ref': 'TG-101-1', 'status': 'PAID'}},
                })
            raise AssertionError(f'Unexpected request: {request.method} {request.url.path}')

        gw = PaymentGatewayClient(
            'http://127.0.0.1:3000/api/v1', 'TEAM_MAIL:secret',
            client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        cfg = SimpleNamespace(
            owner_id=999, admin_ids=frozenset({999}), max_order_quantity=100,
            payment_gateway_configured=True,
        )
        ctrl = TelegramController(service, cfg, gateway=gw)
        msg = SimpleNamespace(
            from_user=SimpleNamespace(id=101, full_name='TG User'),
            chat=SimpleNamespace(type='private'),
            answer=AsyncMock(),
            answer_photo=AsyncMock(),
        )
        st = SimpleNamespace(clear=AsyncMock(), set_state=AsyncMock(), get_data=AsyncMock(return_value={}), get_state=AsyncMock(return_value=None), update_data=AsyncMock())

        # 1. Menu shows Gateway options
        cb_topup = SimpleNamespace(from_user=msg.from_user, message=msg, data='topup', answer=AsyncMock())
        asyncio.run(ctrl.callback(cb_topup, st))
        markup = msg.answer.await_args.kwargs['reply_markup']
        assert any('พร้อมเพย์' in btn.text for row in markup.inline_keyboard for btn in row)

        # 2. PromptPay QR creation sends photo
        cb_bank = SimpleNamespace(from_user=msg.from_user, message=msg, data='gwbank:300', answer=AsyncMock())
        asyncio.run(ctrl.callback(cb_bank, st))
        msg.answer_photo.assert_awaited_once()
        assert '300.42' in msg.answer_photo.await_args.kwargs['caption']

        # 3. USDT BEP20 creation shows wallet address
        cb_usdt = SimpleNamespace(from_user=msg.from_user, message=msg, data='gwusdt:10', answer=AsyncMock())
        asyncio.run(ctrl.callback(cb_usdt, st))
        assert '0xABCDEF123456' in msg.answer.await_args.args[0]

        # 4. Status check credits user
        cb_check = SimpleNamespace(from_user=msg.from_user, message=msg, data='gwcheck:gw-tg-1', answer=AsyncMock())
        asyncio.run(ctrl.callback(cb_check, st))
        assert service.get_user(101)['balance_units'] > 0
    finally:
        engine.dispose()


def test_web_platform_and_store_api_flow():
    engine, service = _make_service()
    try:
        service.import_emails(1, 'w1@example.com\nw2@example.com\nw3@example.com')

        def handler(request):
            if request.method == 'POST' and request.url.path == '/api/v1/orders':
                return httpx.Response(201, json={
                    'success': True,
                    'data': {'order': {
                        'id': 'gw-web-1', 'order_ref': 'WEB-555-ABCD',
                        'uniqueAmountBaht': '100.34',
                        'expires_at': (datetime.now(UTC) + timedelta(minutes=15)).isoformat(),
                        'qrDataUrl': 'data:image/png;base64,ZmFrZQ==',
                    }},
                })
            if request.method == 'GET' and request.url.path == '/api/v1/orders/gw-web-1/status':
                return httpx.Response(200, json={
                    'success': True,
                    'data': {'order': {'id': 'gw-web-1', 'order_ref': 'WEB-555-ABCD', 'status': 'PAID'}},
                })
            raise AssertionError(f'Unexpected request: {request.method} {request.url.path}')

        gw = PaymentGatewayClient(
            'http://127.0.0.1:3000/api/v1', 'TEAM_MAIL:secret',
            client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        settings = SimpleNamespace(
            supabase_url='https://example.supabase.co',
            supabase_publishable_key='public',
            web_admin_subjects=frozenset({'admin-sub'}),
            public_base_url='https://testserver',
            owner_id=1,
            session_secret='a' * 40,
            allowed_hosts=('testserver',),
            store_api_key='store-secret-xyz',
            payment_gateway_configured=True,
        )
        c = TestClient(create_app(service, settings, gateway=gw), base_url='https://testserver')

        # Auth check
        assert c.get('/api/v1/store/catalog').status_code == 401
        headers = {'X-Store-API-Key': 'store-secret-xyz'}

        # Catalog
        cat = c.get('/api/v1/store/catalog', headers=headers)
        assert cat.status_code == 200
        assert cat.json()['available_emails'] == 3

        # Sync web user
        synced = c.post('/api/v1/store/users/sync', headers=headers, json={'user_id': 555, 'name': 'Web Guest'})
        assert synced.status_code == 200
        assert synced.json()['user']['platform'] == 'web'

        # Topup via gateway & poll status
        topup = c.post('/api/v1/store/topups', headers=headers, json={
            'user_id': 555, 'payment_method': 'BANK_TRANSFER', 'amount_baht': 100,
        })
        assert topup.status_code == 201
        assert topup.json()['topup']['platform'] == 'web'

        st = c.get('/api/v1/store/topups/gw-web-1/status', headers=headers)
        assert st.status_code == 200
        assert st.json()['status'] == 'PAID'

        # Purchase emails directly via Store API
        order = c.post('/api/v1/store/orders', headers=headers, json={
            'user_id': 555, 'quantity': 2, 'request_key': 'web-order-1',
        })
        assert order.status_code == 201
        data = order.json()['order']
        assert data['platform'] == 'web'
        assert data['status'] == 'delivered'
        assert data['emails'] == ['w1@example.com', 'w2@example.com']

        with service.factory() as session:
            topics = [row.topic for row in session.query(Outbox).all()]
        assert 'telegram_order' not in topics
        assert 'telegram_topup' not in topics
    finally:
        engine.dispose()


def test_web_guest_checkout_no_login_end_to_end():
    engine, service = _make_service()
    try:
        service.import_emails(1, 'g1@example.com\ng2@example.com\ng3@example.com\ng4@example.com')
        state = {'paid': False}

        def handler(request):
            if request.method == 'POST' and request.url.path == '/api/v1/orders':
                return httpx.Response(201, json={
                    'success': True,
                    'data': {'order': {
                        'id': 'gw-guest-1', 'order_ref': 'GUEST-2-ABCD',
                        'uniqueAmountBaht': '21.42',
                        'expires_at': (datetime.now(UTC) + timedelta(minutes=15)).isoformat(),
                        'qrDataUrl': 'data:image/png;base64,ZmFrZQ==',
                    }},
                })
            if request.method == 'GET' and request.url.path == '/api/v1/orders/gw-guest-1/status':
                return httpx.Response(200, json={
                    'success': True,
                    'data': {'order': {
                        'id': 'gw-guest-1',
                        'order_ref': 'GUEST-2-ABCD',
                        'status': 'PAID' if state['paid'] else 'PENDING',
                    }},
                })
            raise AssertionError(f'Unexpected request: {request.method} {request.url.path}')

        gw = PaymentGatewayClient(
            'http://127.0.0.1:3000/api/v1', 'TEAM_MAIL:secret',
            client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        settings = SimpleNamespace(
            supabase_url='https://example.supabase.co',
            supabase_publishable_key='public',
            web_admin_subjects=frozenset({'admin-sub'}),
            public_base_url='https://testserver',
            owner_id=1,
            session_secret='a' * 40,
            allowed_hosts=('testserver',),
            store_api_key='store-secret-xyz',
            max_order_quantity=100,
            payment_gateway_configured=True,
        )
        c = TestClient(create_app(service, settings, gateway=gw), base_url='https://testserver')
        headers = {'X-Store-API-Key': 'store-secret-xyz'}

        # 1. Create guest checkout without any user login
        created = c.post('/api/v1/store/guest-checkout', headers=headers, json={'quantity': 2})
        assert created.status_code == 201
        body = created.json()
        assert body['status'] == 'PENDING'
        assert body['quantity'] == 2
        assert body['payment']['uniqueAmountBaht'] == '21.42'
        gw_id = body['gateway_order_id']

        # 2. Poll while PENDING -> does not allocate emails
        pending = c.get(f'/api/v1/store/guest-checkout/{gw_id}', headers=headers)
        assert pending.status_code == 200
        assert pending.json()['status'] == 'PENDING'
        assert service.get_stock() == 4

        # 3. Payment settles -> allocates 2 emails & returns them
        state['paid'] = True
        paid = c.get(f'/api/v1/store/guest-checkout/{gw_id}', headers=headers)
        assert paid.status_code == 200
        paid_json = paid.json()
        assert paid_json['status'] == 'PAID'
        assert paid_json['order']['emails'] == ['g1@example.com', 'g2@example.com']
        assert service.get_stock() == 2

        # 4. Idempotent replay on second poll -> same emails, no extra stock deduction
        replay = c.get(f'/api/v1/store/guest-checkout/{gw_id}', headers=headers)
        assert replay.status_code == 200
        assert replay.json()['order']['emails'] == ['g1@example.com', 'g2@example.com']
        assert service.get_stock() == 2
    finally:
        engine.dispose()
