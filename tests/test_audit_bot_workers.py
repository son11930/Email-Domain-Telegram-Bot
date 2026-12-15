"""TDD regression tests for bot, worker, payment, slipok, and CLI audit findings."""
from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramEntityTooLarge,
    TelegramMigrateToChat,
    TelegramNotFound,
)
from aiogram.methods import AnswerCallbackQuery, SendMessage

from team_mail_bot import cli
from team_mail_bot.config import Settings
from team_mail_bot.core import DomainError
from team_mail_bot.payment_gateway import (
    GatewayPaymentPoller,
    PaymentGatewayClient,
    PaymentGatewayError,
)
from team_mail_bot.payments import BinancePayClient, PaymentError, PaymentPoller
from team_mail_bot.slipok import SlipOKClient, SlipOKError
from team_mail_bot.telegram_bot import TelegramController
from team_mail_bot.workers import DeliveryError, DiscordNotifier, OutboxWorker


def _run(coro):
    return asyncio.run(coro)


class _MemState:
    def __init__(self, name=None, data=None):
        self.name = name
        self.data = dict(data or {})

    async def clear(self):
        self.name, self.data = None, {}

    async def get_state(self):
        return self.name

    async def set_state(self, value):
        self.name = value

    async def get_data(self):
        return self.data.copy()

    async def update_data(self, **kwargs):
        self.data = {**self.data, **kwargs}


def _msg(user_id=1, text=''):
    return SimpleNamespace(
        from_user=SimpleNamespace(id=user_id, full_name='User'),
        chat=SimpleNamespace(type='private'),
        text=text,
        document=None,
        photo=None,
        answer=AsyncMock(),
        answer_photo=AsyncMock(),
    )


def _cb(data, user_id=1, answer=None):
    return SimpleNamespace(
        from_user=SimpleNamespace(id=user_id, full_name='User'),
        message=_msg(user_id),
        data=data,
        answer=answer or AsyncMock(),
    )


# ---------------------------------------------------------------------------
# 1. C1: OutboxWorker ordering and skip-on-failed/review status
# ---------------------------------------------------------------------------

def test_c1_expand_order_enqueues_email_text_before_document():
    enqueued = []
    svc = SimpleNamespace(
        claim_outbox=lambda limit=20: [{
            'id': 10, 'topic': 'telegram_order', 'payload': {'order_id': 'ord-1', 'user_id': 7},
            'attempts': 1, 'lease_token': 'tok',
        }],
        get_order=lambda uid, oid: {
            'id': oid, 'user_id': uid, 'emails': ['a@example.org', 'b@example.org'],
            'quantity': 2, 'total_units': 60_000_000, 'balance_units': 40_000_000,
            'status': 'pending',
        },
        enqueue=lambda topic, payload, dedupe_key: enqueued.append((topic, payload, dedupe_key)),
        finish_outbox=Mock(return_value=True),
    )
    _run(OutboxWorker(svc, SimpleNamespace(), SimpleNamespace()).run_once())
    kinds = [(t, p.get('delivery_kind')) for t, p, _ in enqueued]
    assert kinds == [
        ('telegram_text', 'email'),
        ('telegram_document', None),
        ('telegram_text', 'summary'),
    ]


@pytest.mark.parametrize('status', ['refunded', 'failed', 'partial_failed', 'delivery_review'])
@pytest.mark.parametrize('topic,payload', [
    ('telegram_document', {'user_id': 7, 'order_id': 'o1', 'emails': ['a@e.org', 'b@e.org']}),
    ('telegram_text', {'user_id': 7, 'order_id': 'o1', 'delivery_kind': 'summary', 'text': 'summary'}),
])
def test_c1_deliver_skips_document_and_summary_on_failed_or_review_orders(status, topic, payload):
    svc = SimpleNamespace(
        claim_outbox=lambda limit=20: [{
            'id': 11, 'topic': topic, 'payload': payload, 'attempts': 1, 'lease_token': 'tok',
        }],
        get_order=lambda uid, oid: {
            'id': oid, 'user_id': uid, 'emails': ['a@e.org', 'b@e.org'], 'status': status,
        },
        finish_outbox=Mock(return_value=True),
    )
    bot = SimpleNamespace(send_document=AsyncMock(), send_message=AsyncMock())
    _run(OutboxWorker(svc, bot, SimpleNamespace()).run_once())
    bot.send_document.assert_not_awaited()
    bot.send_message.assert_not_awaited()
    assert svc.finish_outbox.call_args.args[:2] == (11, True)


# ---------------------------------------------------------------------------
# 2. C5: Binance null payerInfo, poison row isolation, payments_loop isolation
# ---------------------------------------------------------------------------

def test_c5_binance_null_payer_info_accepted_and_non_dict_still_rejected():
    now = datetime(2026, 10, 20, tzinfo=UTC)
    ms = int(now.timestamp() * 1000)

    def make_client(row):
        transport = httpx.MockTransport(
            lambda req: httpx.Response(200, json={'success': True, 'code': '000000', 'data': [row]})
        )
        return BinancePayClient('k', 's', '123', client=httpx.Client(transport=transport))

    base = {
        'transactionId': 'tx-null-payer', 'transactionTime': ms, 'amount': '2.50',
        'currency': 'USDT', 'orderType': 'C2C', 'receiverInfo': {'binanceId': '123'},
    }
    rows = make_client({**base, 'payerInfo': None}).history(now, now)
    assert len(rows) == 1
    assert rows[0]['transaction_id'] == 'tx-null-payer'

    with pytest.raises(PaymentError):
        make_client({**base, 'payerInfo': 'not-a-dict'}).history(now, now)


def test_c5_payment_poller_isolates_domain_error_poison_row(caplog):
    now = datetime(2026, 10, 20, tzinfo=UTC)
    recorded = []
    checkpoint = {'value': now - timedelta(minutes=5)}

    class FakeSvc:
        def get_checkpoint(self, key):
            return checkpoint['value']

        def set_checkpoint(self, key, value):
            checkpoint['value'] = value

        def record_payment(self, **kwargs):
            if kwargs['transaction_id'] == 'poison':
                raise DomainError('Amount exceeds MAX_UNITS secret-value')
            recorded.append(kwargs['transaction_id'])

    class FakeReader:
        def history(self, start, end):
            return [
                {'transaction_id': 'poison', 'amount_units': 10**18},
                {'transaction_id': 'good-1', 'amount_units': 100_000_000},
            ]

    with caplog.at_level(logging.WARNING, logger='team_mail_bot.payments'):
        count = PaymentPoller(FakeReader(), FakeSvc()).poll_once(now)
    assert recorded == ['good-1']
    assert count == 1
    assert checkpoint['value'] == now
    assert any('DomainError' in r.getMessage() and 'secret-value' not in r.getMessage() for r in caplog.records)


def test_c5_cli_payments_loop_isolates_binance_failure_from_gateway(monkeypatch):
    import aiogram

    from team_mail_bot import payment_gateway, payments, workers

    bot = SimpleNamespace(session=SimpleNamespace(close=AsyncMock()))
    reader = SimpleNamespace(close=Mock())
    gw_client = SimpleNamespace(close=Mock())
    discord = SimpleNamespace(close=Mock())
    gw_poll = Mock(return_value=2)
    expire_gw = Mock(return_value=1)
    svc = SimpleNamespace(
        expire_topups=Mock(side_effect=RuntimeError('topup err')),
        expire_bank_topups=Mock(return_value=0),
        expire_gateway_topups=expire_gw,
    )
    monkeypatch.setattr(aiogram, 'Bot', lambda token: bot)
    monkeypatch.setattr(payments, 'BinancePayClient', lambda *a, **kw: reader)
    monkeypatch.setattr(payments, 'PaymentPoller', lambda *a, **kw: SimpleNamespace(
        poll_once=Mock(side_effect=PaymentError('binance down'))
    ))
    monkeypatch.setattr(payment_gateway, 'PaymentGatewayClient', lambda *a, **kw: gw_client)
    monkeypatch.setattr(payment_gateway, 'GatewayPaymentPoller', lambda *a, **kw: SimpleNamespace(
        poll_once=gw_poll
    ))
    async def wait_forever():
        await asyncio.Event().wait()

    monkeypatch.setattr(workers, 'DiscordNotifier', lambda *a: discord)
    monkeypatch.setattr(workers, 'OutboxWorker', lambda *a: SimpleNamespace(run_once=wait_forever))

    async def stop(_):
        raise asyncio.CancelledError()

    monkeypatch.setattr(cli.asyncio, 'sleep', stop)
    cfg = Settings(
        binance_api_key='k', binance_api_secret='s', binance_receiver_id='r',
        payment_gateway_url='http://127.0.0.1:3000/api/v1', payment_gateway_api_key='gw-key',
    )
    with pytest.raises(asyncio.CancelledError):
        _run(cli.run_worker(cfg, svc))
    expire_gw.assert_called_once()
    gw_poll.assert_called_once()


# ---------------------------------------------------------------------------
# 3. H1, H12, M11: DeliveryError backoff/permanent, Telegram permanent errors, finish guard
# ---------------------------------------------------------------------------

def test_h1_delivery_error_defaults_and_discord_permanent_statuses():
    err = DeliveryError('transient')
    assert err.retry_seconds is None
    assert err.permanent is False

    for code in (400, 401, 403, 404):
        client = httpx.Client(transport=httpx.MockTransport(lambda req, c=code: httpx.Response(c)))
        notifier = DiscordNotifier(
            'https://discord.com/api/webhooks/1/t', 'https://discord.com/api/webhooks/2/t', client=client
        )
        with pytest.raises(DeliveryError) as exc_info:
            notifier.send('discord_topup', {})
        assert exc_info.value.permanent is True

    client_500 = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(500)))
    notifier_500 = DiscordNotifier(
        'https://discord.com/api/webhooks/1/t', 'https://discord.com/api/webhooks/2/t', client=client_500
    )
    with pytest.raises(DeliveryError) as exc_500:
        notifier_500.send('discord_topup', {})
    assert exc_500.value.permanent is False
    assert exc_500.value.retry_seconds is None


def test_h1_h12_outbox_backoff_permanent_telegram_and_non_email_attempt_cap():
    finished = []

    def make_worker(job, bot_exc=None, discord_exc=None):
        finished.clear()
        svc = SimpleNamespace(
            claim_outbox=lambda limit=20: [job],
            get_order=lambda uid, oid: {'id': oid, 'emails': ['a@e.org'], 'status': 'pending'},
            finish_outbox=lambda jid, ok, **kw: finished.append((jid, ok, kw)) or True,
        )
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=bot_exc))
        discord = SimpleNamespace(send=Mock(side_effect=discord_exc))
        return OutboxWorker(svc, bot, discord)

    # Exponential backoff when DeliveryError.retry_seconds is None (attempts=4 -> 2**4 * 5 = 80s)
    w = make_worker({'id': 1, 'topic': 'discord_topup', 'payload': {}, 'attempts': 4},
                    discord_exc=DeliveryError('Discord delivery failed'))
    _run(w.run_once())
    assert finished[0][2]['retry_seconds'] == 80
    assert finished[0][2]['permanent_failure'] is False

    # Permanent DeliveryError (e.g. Discord 404) marks permanent_failure=True immediately
    w = make_worker({'id': 2, 'topic': 'discord_topup', 'payload': {}, 'attempts': 1},
                    discord_exc=DeliveryError('Discord rejected', permanent=True))
    _run(w.run_once())
    assert finished[0][2]['permanent_failure'] is True

    # Non-email job at attempts >= 12 becomes permanent_failure=True
    w = make_worker({'id': 3, 'topic': 'discord_order', 'payload': {}, 'attempts': 12},
                    discord_exc=DeliveryError('Discord unavailable'))
    _run(w.run_once())
    assert finished[0][2]['permanent_failure'] is True

    # Email job at attempts >= 12 with transient error stays retryable (permanent_failure=False)
    w = make_worker({
        'id': 4, 'topic': 'telegram_text',
        'payload': {'user_id': 7, 'order_id': 'o1', 'delivery_kind': 'email', 'email_count': 1, 'text': 'a@e.org'},
        'attempts': 15,
    }, bot_exc=RuntimeError('transient network'))
    _run(w.run_once())
    assert finished[0][2]['permanent_failure'] is False

    # TelegramNotFound, TelegramEntityTooLarge, TelegramMigrateToChat mark permanent_failure=True
    method = SendMessage(chat_id=7, text='x')
    for exc in (
        TelegramNotFound(method=method, message='not found'),
        TelegramEntityTooLarge(method=method, message='too large'),
        TelegramMigrateToChat(method=method, message='migrated', migrate_to_chat_id=99),
    ):
        w = make_worker({
            'id': 5, 'topic': 'telegram_text',
            'payload': {'user_id': 7, 'order_id': 'o1', 'delivery_kind': 'email', 'email_count': 1, 'text': 'a@e.org'},
            'attempts': 1,
        }, bot_exc=exc)
        _run(w.run_once())
        assert finished[0][2]['permanent_failure'] is True


def test_m11_finish_outbox_guarded_and_logs_warning_on_false(caplog):
    # finish_outbox returning False logs lease warning
    svc_false = SimpleNamespace(
        claim_outbox=lambda limit=20: [{'id': 20, 'topic': 'discord_topup', 'payload': {}, 'attempts': 1}],
        finish_outbox=Mock(return_value=False),
    )
    with caplog.at_level(logging.WARNING, logger='team_mail_bot.workers'):
        _run(OutboxWorker(svc_false, SimpleNamespace(), SimpleNamespace(send=Mock())).run_once())
    assert any('lease' in r.getMessage().lower() or '20' in r.getMessage() for r in caplog.records)

    # finish_outbox raising DomainError does not crash run_once
    svc_err = SimpleNamespace(
        claim_outbox=lambda limit=20: [{'id': 21, 'topic': 'discord_topup', 'payload': {}, 'attempts': 1}],
        finish_outbox=Mock(side_effect=DomainError('MAX_UNITS')),
    )
    assert _run(OutboxWorker(svc_err, SimpleNamespace(), SimpleNamespace(send=Mock(side_effect=RuntimeError()))).run_once()) == 1


# ---------------------------------------------------------------------------
# 4. H9: GatewayPaymentPoller FAILED/REFUNDED, 404/410 expired, structured logs
# ---------------------------------------------------------------------------

def test_h9_gateway_poller_terminal_states_and_404_410_expiry(caplog):
    past = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    future = (datetime.now(UTC) + timedelta(minutes=10)).isoformat()
    marked = []
    rows = [
        {'gateway_order_id': 'gw-failed', 'expires_at': future},
        {'gateway_order_id': 'gw-refunded', 'expires_at': future},
        {'gateway_order_id': 'gw-404-old', 'expires_at': past},
        {'gateway_order_id': 'gw-410-old', 'expires_at': past},
        {'gateway_order_id': 'gw-404-new', 'expires_at': future},
    ]
    svc = SimpleNamespace(
        list_pending_gateway_topups=lambda: rows,
        mark_gateway_topup_status=lambda gid, st: marked.append((gid, st)),
        complete_gateway_topup=Mock(),
    )

    def handler(req):
        if req.url.path.endswith('/gw-failed/status'):
            return httpx.Response(200, json={'success': True, 'data': {'order': {'id': 'gw-failed', 'status': 'FAILED'}}})
        if req.url.path.endswith('/gw-refunded/status'):
            return httpx.Response(200, json={'success': True, 'data': {'order': {'id': 'gw-refunded', 'status': 'REFUNDED'}}})
        if req.url.path.endswith('/gw-404-old/status') or req.url.path.endswith('/gw-404-new/status'):
            return httpx.Response(404, json={'success': False, 'error': 'not found'})
        return httpx.Response(410, json={'success': False, 'error': 'gone'})

    gw = PaymentGatewayClient(
        'http://127.0.0.1:3000/api/v1', 'raw-key',
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    with caplog.at_level(logging.WARNING, logger='team_mail_bot.payment_gateway'):
        updated = GatewayPaymentPoller(gw, svc).poll_once()

    assert updated == 4
    assert marked == [
        ('gw-failed', 'failed'),
        ('gw-refunded', 'cancelled'),
        ('gw-404-old', 'expired'),
        ('gw-410-old', 'expired'),
    ]
    assert any('gw-404-new' in r.getMessage() and '404' in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# 5. C3, H11, H12, M12, M13: TelegramController & SlipOK fixes
# ---------------------------------------------------------------------------

def test_c3_telegram_buy_passes_platform_telegram():
    svc = SimpleNamespace(
        get_user=Mock(return_value={'name': 'U', 'balance_units': 100_000_000}),
        get_price=Mock(return_value=30_000_000),
        purchase=Mock(return_value={'id': 'o1', 'status': 'pending'}),
    )
    cfg = SimpleNamespace(owner_id=99, admin_ids=frozenset({99}), max_order_quantity=100)
    ctrl = TelegramController(svc, cfg)
    _run(ctrl.buy(_msg(1), 1, 1, 'tg:1:abc', 30_000_000))
    assert svc.purchase.call_args.kwargs['platform'] == 'telegram'


def test_h11_gateway_cancel_requires_gateway_and_credits_on_200_paid():
    svc = SimpleNamespace(
        get_user_gateway_topup=Mock(return_value={'gateway_order_id': 'gw-1', 'status': 'pending'}),
        mark_gateway_topup_status=Mock(),
        complete_gateway_topup=Mock(return_value={'balance_units': 500_000_000}),
    )
    cfg = SimpleNamespace(owner_id=99, admin_ids=frozenset({99}), max_order_quantity=100)

    # Without gateway client -> refuse local cancel
    ctrl_no_gw = TelegramController(svc, cfg, gateway=None)
    msg = _msg(1)
    _run(ctrl_no_gw.gateway_cancel_topup(msg, 1, 'gw-1', _MemState()))
    svc.mark_gateway_topup_status.assert_not_called()

    # With gateway returning HTTP 200 status=PAID on /cancel -> delegate to gateway_check_status
    def handler(req):
        if req.url.path.endswith('/cancel'):
            return httpx.Response(200, json={'success': True, 'data': {'order': {'id': 'gw-1', 'status': 'PAID'}}})
        return httpx.Response(200, json={'success': True, 'data': {'order': {'id': 'gw-1', 'status': 'PAID', 'order_ref': 'R1'}}})

    gw = PaymentGatewayClient('http://127.0.0.1:3000/api/v1', 'raw-key',
                              client=httpx.Client(transport=httpx.MockTransport(handler)))
    ctrl = TelegramController(svc, cfg, gateway=gw)
    _run(ctrl.gateway_cancel_topup(_msg(1), 1, 'gw-1', _MemState()))
    svc.mark_gateway_topup_status.assert_not_called()
    svc.complete_gateway_topup.assert_called_once()


def test_h12_m13_topup_fsm_binance_guards_stale_callback_and_confirm_bulk_state():
    svc = SimpleNamespace(
        ensure_user=Mock(),
        get_user=Mock(return_value={'name': 'U', 'balance_units': 100_000_000}),
        get_price=Mock(return_value=30_000_000),
        request_topup=Mock(),
        purchase=Mock(return_value={'id': 'o1', 'status': 'pending'}),
    )
    cfg = SimpleNamespace(
        owner_id=99, admin_ids=frozenset({99}), max_order_quantity=100,
        payment_gateway_configured=True, binance_configured=False,
    )
    gw = SimpleNamespace()
    ctrl = TelegramController(svc, cfg, gateway=gw)
    ui = _MemState('bulk')

    # topup with payment gateway active must NOT set state='topup'
    _run(ctrl.callback(_cb('topup'), ui))
    assert ui.name is None

    # method:binance, fund:5, and stale state='topup' must all be blocked when binance_configured=False
    _run(ctrl.callback(_cb('method:binance'), ui))
    assert ui.name is None
    _run(ctrl.callback(_cb('fund:5'), ui))
    _run(ctrl.message(_msg(1, text='5'), _MemState('topup')))
    svc.request_topup.assert_not_called()

    # Stale callback.answer() raising TelegramBadRequest must not abort action
    stale_answer = AsyncMock(side_effect=TelegramBadRequest(
        method=AnswerCallbackQuery(callback_query_id='1'), message='query is too old'
    ))
    cb = _cb('topup', answer=stale_answer)
    _run(ctrl.callback(cb, _MemState()))
    cb.message.answer.assert_awaited_once()

    # confirm_bulk clears FSM state name before buy
    bulk_ui = _MemState('bulk', {'nonce': 'abcdef1234567890', 'quantity': 1, 'price': 30_000_000})
    _run(ctrl.confirm_bulk(_msg(1), bulk_ui, 'buy:abcdef1234567890', 1))
    assert bulk_ui.name is None
    svc.purchase.assert_called_once()


def test_h12_slipok_bool_amount_and_thai_filename_and_release_and_codes():
    # 1. SlipOK _normalize catches TypeError on bool amount
    png = b'\x89PNG\r\n\x1a\n' + b'payload'
    client = SlipOKClient('key', 'branch1', client=httpx.Client(transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json={
            'success': True,
            'data': {
                'success': True, 'transRef': 'r1', 'transTimestamp': '2026-10-23T02:00:00Z',
                'amount': True, 'countryCode': 'TH', 'paidLocalCurrency': '764',
                'receiver': {'displayName': 'A', 'account': {'value': '123'}},
            },
        })
    )))
    with pytest.raises(SlipOKError, match='amount'):
        client.verify_slip(png, 'slip.png', Decimal('150.00'))

    # 2. TelegramController normalizes Thai/space filename, releases on 1010/None, shows distinct codes
    def run_slip(code, filename='สลิป 1.jpg'):
        svc = SimpleNamespace(
            ensure_user=Mock(),
            get_bank_topup=Mock(return_value={'id': 'b1', 'status': 'pending', 'expected_satang': 15000}),
            reserve_slip_verification=Mock(),
            release_slip_verification=Mock(return_value=True),
            complete_bank_topup=Mock(),
        )
        validate_mock = Mock(return_value='image/jpeg')
        verify_mock = Mock(side_effect=SlipOKError('err', code=code))
        ctrl = TelegramController(
            svc, SimpleNamespace(owner_id=99, admin_ids=frozenset({99}), max_order_quantity=100),
            slipok=SimpleNamespace(validate_image=validate_mock, verify_slip=verify_mock),
        )
        msg = _msg(1, text='')
        msg.document = SimpleNamespace(file_name=filename, file_id='f1', file_size=20)
        msg.bot = SimpleNamespace(
            get_file=AsyncMock(return_value=SimpleNamespace(file_path='p')),
            download_file=AsyncMock(side_effect=lambda _p, destination: destination.write(b'\xff\xd8\xff' + b'x' * 17)),
        )
        _run(ctrl.message(msg, _MemState('bank_slip', {'bank_topup_id': 'b1'})))
        return svc, validate_mock, msg.answer.await_args.args[0]

    svc_1010, val_mock, txt_1010 = run_slip(1010)
    assert val_mock.call_args.args[1] == 'slip.jpg'
    svc_1010.release_slip_verification.assert_called_once()

    svc_none, _, _ = run_slip(None)
    svc_none.release_slip_verification.assert_called_once()

    svc_1012, _, txt_1012 = run_slip(1012)
    svc_1012.release_slip_verification.assert_not_called()

    _, _, txt_1013 = run_slip(1013)
    _, _, txt_1014 = run_slip(1014)
    assert len({txt_1010, txt_1012, txt_1013, txt_1014}) == 4


def test_m12_gateway_topup_wallet_check_compensating_cancel_and_qr_fallback():
    cancelled = []
    cfg = SimpleNamespace(owner_id=99, admin_ids=frozenset({99}), max_order_quantity=100, payment_gateway_configured=True)

    # 1. Empty USDT wallet cancels upstream order and skips DB write
    gw_empty = SimpleNamespace(
        create_order=Mock(return_value={'id': 'gw-no-wallet', 'order_ref': 'R1', 'uniqueAmountUsdt': '5'}),
        cancel_order=Mock(side_effect=lambda oid: cancelled.append(oid) or {'status': 'CANCELLED'}),
    )
    svc = SimpleNamespace(create_gateway_topup=Mock(), get_bank_rate_satang=Mock(return_value=3450))
    ctrl = TelegramController(svc, cfg, gateway=gw_empty)
    with pytest.raises(PaymentGatewayError):
        _run(ctrl.gateway_usdt_topup(_msg(1), 1, Decimal(5), _MemState()))
    svc.create_gateway_topup.assert_not_called()
    assert cancelled == ['gw-no-wallet']

    # 2. DB failure in create_gateway_topup cancels upstream bank order
    cancelled.clear()
    gw_bank = SimpleNamespace(
        create_order=Mock(return_value={'id': 'gw-db-fail', 'order_ref': 'R2', 'uniqueAmountBaht': '150'}),
        cancel_order=Mock(side_effect=lambda oid: cancelled.append(oid) or {'status': 'CANCELLED'}),
    )
    svc_fail = SimpleNamespace(
        get_bank_rate_satang=Mock(return_value=3450),
        create_gateway_topup=Mock(side_effect=DomainError('db error')),
    )
    ctrl_fail = TelegramController(svc_fail, cfg, gateway=gw_bank)
    with pytest.raises(DomainError):
        _run(ctrl_fail.gateway_bank_topup(_msg(1), 1, 150, _MemState()))
    assert cancelled == ['gw-db-fail']

    # 3. Corrupt QR base64 / answer_photo failure falls back to message.answer
    gw_qr = SimpleNamespace(
        create_order=Mock(return_value={
            'id': 'gw-bad-qr', 'order_ref': 'R3', 'uniqueAmountBaht': '150',
            'qrDataUrl': 'data:image/png;base64,!!!not-valid-base64!!!',
        }),
        cancel_order=Mock(),
    )
    svc_ok = SimpleNamespace(
        get_bank_rate_satang=Mock(return_value=3450),
        create_gateway_topup=Mock(return_value={
            'amount_satang': 15000, 'credited_units': 434_782_608, 'order_ref': 'R3',
            'expires_at': (datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
        }),
    )
    msg = _msg(1)
    _run(TelegramController(svc_ok, cfg, gateway=gw_qr).gateway_bank_topup(msg, 1, 150, _MemState()))
    msg.answer.assert_awaited_once()
    assert '150.00' in msg.answer.await_args.args[0]


# ---------------------------------------------------------------------------
# 6. H5 & M8: CLI forwarded_allow_ips, isolated close(), engine dispose()
# ---------------------------------------------------------------------------

def test_h5_m8_cli_forwarded_allow_ips_and_engine_dispose(monkeypatch):
    import uvicorn

    import team_mail_bot.admin_web as web
    from team_mail_bot import logging_utils

    settings = Settings(
        database_url='postgresql+psycopg://u:test-pass-123@db.example/db',
        supabase_url='https://project.supabase.co', supabase_publishable_key='key',
        web_admin_subjects=frozenset({'subject'}), session_secret='x' * 40,
    )
    dispose = Mock()
    svc = SimpleNamespace(factory=SimpleNamespace(kw={'bind': SimpleNamespace(dispose=dispose)}))
    monkeypatch.setattr(logging_utils, 'protect_logs', lambda s: None)
    monkeypatch.setattr(cli.Settings, 'from_env', classmethod(lambda cls: settings))
    monkeypatch.setattr(cli, 'build_service', lambda s: svc)
    monkeypatch.setattr(web, 'create_app', lambda *args: object())
    run_mock = Mock()
    monkeypatch.setattr(uvicorn, 'run', run_mock)
    monkeypatch.setenv('FORWARDED_ALLOW_IPS', '172.18.0.1,127.0.0.1')

    assert cli.main(['web']) == 0
    assert run_mock.call_args.kwargs['forwarded_allow_ips'] == '172.18.0.1,127.0.0.1'
    dispose.assert_called_once()


def test_m8_run_bot_and_run_worker_isolate_close_failures(monkeypatch):
    import aiogram

    import team_mail_bot.telegram_bot as telegram
    from team_mail_bot import payment_gateway, payments, slipok, workers

    # run_bot isolates failing bot.session.close() and slipok.close() so gateway still closes
    bot = SimpleNamespace(session=SimpleNamespace(close=AsyncMock(side_effect=RuntimeError('bot close'))))
    slip = SimpleNamespace(close=Mock(side_effect=RuntimeError('slip close')))
    gw = SimpleNamespace(close=Mock())
    disp = SimpleNamespace(include_router=Mock(), start_polling=AsyncMock(side_effect=RuntimeError('poll')))
    monkeypatch.setattr(aiogram, 'Bot', lambda token: bot)
    monkeypatch.setattr(aiogram, 'Dispatcher', lambda: disp)
    monkeypatch.setattr(slipok, 'SlipOKClient', lambda *a, **kw: slip)
    monkeypatch.setattr(payment_gateway, 'PaymentGatewayClient', lambda *a, **kw: gw)
    monkeypatch.setattr(telegram, 'create_router', lambda *a, **kw: object())

    cfg = Settings(
        slipok_api_key='k', slipok_branch_id='b', bank_account_name='n', bank_account_number='1',
        payment_gateway_url='http://127.0.0.1:3000/api/v1', payment_gateway_api_key='gw-k',
    )
    with pytest.raises(RuntimeError, match='poll'):
        _run(cli.run_bot(cfg, object()))
    slip.close.assert_called_once()
    gw.close.assert_called_once()

    # run_worker isolates failing reader.close() so discord still closes
    bot2 = SimpleNamespace(session=SimpleNamespace(close=AsyncMock(side_effect=RuntimeError('bot2'))))
    reader = SimpleNamespace(close=Mock(side_effect=RuntimeError('reader')))
    discord = SimpleNamespace(close=Mock())
    monkeypatch.setattr(aiogram, 'Bot', lambda token: bot2)
    monkeypatch.setattr(payments, 'BinancePayClient', lambda *a, **kw: reader)
    monkeypatch.setattr(payments, 'PaymentPoller', lambda *a, **kw: SimpleNamespace(poll_once=Mock(return_value=0)))
    async def wait_forever():
        await asyncio.Event().wait()

    monkeypatch.setattr(workers, 'DiscordNotifier', lambda *a: discord)
    monkeypatch.setattr(workers, 'OutboxWorker', lambda *a: SimpleNamespace(run_once=wait_forever))

    async def stop(_):
        raise asyncio.CancelledError()

    monkeypatch.setattr(cli.asyncio, 'sleep', stop)
    with pytest.raises(asyncio.CancelledError):
        _run(cli.run_worker(Settings(), object()))
    reader.close.assert_called_once()
    discord.close.assert_called_once()
