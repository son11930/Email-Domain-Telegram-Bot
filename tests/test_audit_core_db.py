"""TDD regression tests for core/db security & bug audit findings."""
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from team_mail_bot.core import (
    UNITS,
    AppService,
    DomainError,
    _dashboard_daily_orders_query,
    _report_partial_delivery_query,
    utcnow,
)
from team_mail_bot.db import create_session_factory, init_db
from team_mail_bot.models import Base, GatewayTopup, Order, Outbox, User


@pytest.fixture
def service():
    factory = create_session_factory('sqlite+pysqlite:///:memory:')
    init_db(factory)
    yield AppService(factory, topup_daily_limit=100, topup_cooldown_seconds=0)
    factory.kw['bind'].dispose()


def _seed_buyer(service, user_id=7, *, balance=100_000_000, emails=2, platform='telegram'):
    service.ensure_user(user_id, f'User {user_id}', platform=platform)
    service.adjust_credit(1, user_id, delta_units=balance, reason='seed', request_key=f'seed-{user_id}')
    if emails:
        lines = '\n'.join(f'u{user_id}_{i}@example.org' for i in range(emails))
        service.import_emails(1, lines)


def test_models_schema_columns_constraints_and_indexes(service):
    gw_cols = set(GatewayTopup.__table__.columns.keys())
    assert {'guest_quantity', 'locked_price_units', 'guest_token_hash', 'fulfillment_status'} <= gw_cols
    gw_indexes = {idx.name: [c.name for c in idx.columns] for idx in GatewayTopup.__table__.indexes}
    assert 'ix_gateway_topups_status_expires_at' in gw_indexes
    assert 'ix_gateway_topups_gateway_order_id' not in gw_indexes
    assert 'ix_gateway_topups_order_ref' not in gw_indexes
    outbox_indexes = {idx.name for idx in Outbox.__table__.indexes}
    assert 'ix_delivery_outbox_status_available_at' in outbox_indexes

    service.ensure_user(7)
    exp = datetime.now(UTC) + timedelta(minutes=10)
    with pytest.raises(IntegrityError), service.factory.begin() as session:
        session.add(Order(
            id='bad-order', user_id=7, request_key='bad:1', quantity=0,
            price_units=30_000_000, total_units=30_000_000, balance_units=0, status='pending',
        ))
    with pytest.raises(IntegrityError), service.factory.begin() as session:
        session.add(GatewayTopup(
            id='bad-gw-1', gateway_order_id='bad-gw-1', order_ref='BAD-1', user_id=7,
            amount_units=-1, credited_units=UNITS, expires_at=exp,
        ))
    with pytest.raises(IntegrityError), service.factory.begin() as session:
        session.add(GatewayTopup(
            id='bad-gw-2', gateway_order_id='bad-gw-2', order_ref='BAD-2', user_id=7,
            amount_satang=0, amount_units=0, credited_units=UNITS, expires_at=exp,
        ))


def test_init_db_adds_gateway_columns_and_preserves_unique_indexes():
    engine = create_engine('sqlite+pysqlite:///:memory:')
    with engine.begin() as conn:
        conn.execute(text('''CREATE TABLE gateway_topups (
            id VARCHAR(36) PRIMARY KEY, gateway_order_id VARCHAR(128) NOT NULL UNIQUE,
            order_ref VARCHAR(128) NOT NULL UNIQUE, user_id BIGINT NOT NULL,
            platform VARCHAR(20) NOT NULL DEFAULT 'telegram',
            payment_method VARCHAR(30) NOT NULL DEFAULT 'BANK_TRANSFER',
            currency VARCHAR(10) NOT NULL DEFAULT 'THB', amount_satang BIGINT,
            amount_units BIGINT NOT NULL DEFAULT 0, credited_units BIGINT NOT NULL,
            status VARCHAR(24) NOT NULL DEFAULT 'pending', created_at DATETIME NOT NULL,
            expires_at DATETIME NOT NULL, paid_at DATETIME)'''))
    factory = sessionmaker(engine, expire_on_commit=False)
    init_db(factory)
    init_db(factory)
    cols = {col['name'] for col in inspect(engine).get_columns('gateway_topups')}
    assert {'guest_quantity', 'locked_price_units', 'guest_token_hash', 'fulfillment_status'} <= cols
    engine.dispose()

    mock_engine = Mock()
    mock_engine.dialect.name = 'postgresql'
    mock_engine.dialect.identifier_preparer.quote.side_effect = lambda value: value
    executed = []
    mock_conn = Mock()
    mock_conn.scalars.return_value = []
    mock_conn.execute.side_effect = lambda stmt, *a, **kw: executed.append(str(stmt))
    tx = MagicMock()
    tx.__enter__.return_value = mock_conn
    tx.__exit__.return_value = False
    mock_engine.begin.return_value = tx
    from sqlalchemy import Index
    fake_idx = Index('ix_fake_unique', User.name, unique=True)
    User.__table__.indexes.add(fake_idx)
    try:
        from unittest.mock import patch
        with patch.object(Base.metadata, 'create_all'), patch('team_mail_bot.db.inspect') as mock_insp:
            mock_insp.return_value.get_columns.return_value = [
                {'name': n} for n in (
                    'platform', 'delivered_at', 'guest_quantity',
                    'locked_price_units', 'guest_token_hash', 'fulfillment_status',
                )
            ]
            init_db(type('F', (), {'kw': {'bind': mock_engine}})())
    finally:
        User.__table__.indexes.discard(fake_idx)
    assert any('CREATE UNIQUE INDEX IF NOT EXISTS ix_fake_unique' in sql for sql in executed)


def test_migration_sql_has_new_columns_indexes_and_rls():
    sql = Path('migrations/20261215_multi_platform_and_gateway.sql').read_text(encoding='utf-8')
    for expected in (
        'guest_quantity',
        'locked_price_units',
        'guest_token_hash',
        'fulfillment_status',
        'ix_gateway_topups_status_expires_at',
        'ix_delivery_outbox_status_available_at',
        'ALTER TABLE gateway_topups ENABLE ROW LEVEL SECURITY',
        'REVOKE ALL ON TABLE gateway_topups FROM PUBLIC',
        'anon',
        'authenticated',
    ):
        assert expected in sql


def test_c1_completed_telegram_document_suppresses_auto_refund(service):
    _seed_buyer(service, 7, balance=100_000_000, emails=2)
    order = service.purchase(7, 2, 'c1-order')
    parent, = service.claim_outbox()
    service.finish_outbox(parent['id'], True, lease_token=parent['lease_token'])
    service.enqueue('telegram_document', {'order_id': order['id'], 'user_id': 7}, f'doc:{order["id"]}')
    service.enqueue('telegram_text', {
        'order_id': order['id'], 'user_id': 7, 'delivery_kind': 'email',
        'email_count': 2, 'refund_eligible': True, 'text': 'all',
    }, f'txt:{order["id"]}')
    jobs = service.claim_outbox()
    doc = next(j for j in jobs if j['topic'] == 'telegram_document')
    txt = next(j for j in jobs if j['topic'] == 'telegram_text')

    assert service.finish_outbox(doc['id'], True, lease_token=doc['lease_token']) is True
    assert service.finish_outbox(
        txt['id'], False, error='TelegramForbiddenError', permanent_failure=True, lease_token=txt['lease_token'],
    ) is True
    assert service.get_user(7)['balance_units'] == 40_000_000
    assert service.get_order(7, order['id'])['status'] == 'delivery_review'
    notices = [j for j in service.claim_outbox() if j['topic'] == 'telegram_delivery_failure']
    assert len(notices) == 1
    assert notices[0]['payload']['refund_applied'] is False
    assert notices[0]['payload']['review_required'] is True


def test_c2_refund_order_rejects_failed_and_caps_partial_failed(service):
    _seed_buyer(service, 7, balance=200_000_000, emails=3)
    order1 = service.purchase(7, 1, 'c2-failed')
    parent1, = service.claim_outbox()
    service.finish_outbox(parent1['id'], True, lease_token=parent1['lease_token'])
    service.enqueue('telegram_text', {
        'order_id': order1['id'], 'user_id': 7, 'delivery_kind': 'email',
        'email_count': 1, 'refund_eligible': True, 'text': 'e1',
    }, f'c2-fail:{order1["id"]}')
    j1, = service.claim_outbox()
    service.finish_outbox(j1['id'], False, permanent_failure=True, lease_token=j1['lease_token'])
    assert service.get_order(7, order1['id'])['status'] == 'failed'
    with pytest.raises(DomainError):
        service.refund_order(1, order1['id'], 'double refund', 'c2-rk1')
    assert service.get_user(7)['balance_units'] == 200_000_000

    order2 = service.purchase(7, 2, 'c2-partial')
    parent2, = [j for j in service.claim_outbox() if j['topic'] == 'telegram_order']
    service.finish_outbox(parent2['id'], True, lease_token=parent2['lease_token'])
    service.enqueue('telegram_text', {
        'order_id': order2['id'], 'user_id': 7, 'delivery_kind': 'email',
        'email_count': 1, 'refund_eligible': True, 'text': 'ok',
    }, f'c2-ok:{order2["id"]}')
    service.enqueue('telegram_text', {
        'order_id': order2['id'], 'user_id': 7, 'delivery_kind': 'email',
        'email_count': 1, 'refund_eligible': True, 'text': 'bad',
    }, f'c2-bad:{order2["id"]}')
    jobs2 = [j for j in service.claim_outbox() if j['topic'] == 'telegram_text']
    ok_j = next(j for j in jobs2 if j['payload']['text'] == 'ok')
    bad_j = next(j for j in jobs2 if j['payload']['text'] == 'bad')
    service.finish_outbox(ok_j['id'], True, lease_token=ok_j['lease_token'])
    service.finish_outbox(bad_j['id'], False, permanent_failure=True, lease_token=bad_j['lease_token'])
    assert service.get_user(7)['balance_units'] == 170_000_000

    res = service.refund_order(1, order2['id'], 'refund remaining', 'c2-rk2')
    assert res['balance_units'] == 200_000_000
    assert service.get_user(7)['balance_units'] == 200_000_000


def test_c2_finish_outbox_respects_refunded_order_and_cumulative_cap(service):
    _seed_buyer(service, 7, balance=100_000_000, emails=2)
    order = service.purchase(7, 2, 'c2-cap')
    parent, = service.claim_outbox()
    service.finish_outbox(parent['id'], True, lease_token=parent['lease_token'])
    service.enqueue('telegram_text', {
        'order_id': order['id'], 'user_id': 7, 'delivery_kind': 'email',
        'email_count': 2, 'refund_eligible': True, 'text': 'p1',
    }, f'c2-cap-1:{order["id"]}')
    service.enqueue('telegram_text', {
        'order_id': order['id'], 'user_id': 7, 'delivery_kind': 'email',
        'email_count': 1, 'refund_eligible': True, 'text': 'p2',
    }, f'c2-cap-2:{order["id"]}')
    j1, j2 = service.claim_outbox()
    service.finish_outbox(j1['id'], False, permanent_failure=True, lease_token=j1['lease_token'])
    service.finish_outbox(j2['id'], False, permanent_failure=True, lease_token=j2['lease_token'])
    assert service.get_user(7)['balance_units'] == 100_000_000

    service.import_emails(1, 'refunded-race@example.org')
    order2 = service.purchase(7, 1, 'c2-ref-race')
    parent2, = [j for j in service.claim_outbox() if j['topic'] == 'telegram_order']
    service.finish_outbox(parent2['id'], True, lease_token=parent2['lease_token'])
    service.enqueue('telegram_text', {
        'order_id': order2['id'], 'user_id': 7, 'delivery_kind': 'email',
        'email_count': 1, 'refund_eligible': True, 'text': 'race',
    }, f'c2-race:{order2["id"]}')
    part2, = [j for j in service.claim_outbox() if j['topic'] == 'telegram_text']
    with service.factory.begin() as session:
        session.get(Order, order2['id']).status = 'refunded'
    service.finish_outbox(part2['id'], False, permanent_failure=True, lease_token=part2['lease_token'])
    assert service.get_user(7)['balance_units'] == 70_000_000


def test_m3_partial_delivery_review_sets_delivered_at_for_sales_report(service):
    _seed_buyer(service, 7, balance=100_000_000, emails=2)
    order = service.purchase(7, 2, 'm3-order')
    parent, = service.claim_outbox()
    service.finish_outbox(parent['id'], True, lease_token=parent['lease_token'])
    service.enqueue('telegram_document', {'order_id': order['id'], 'user_id': 7}, f'm3-doc:{order["id"]}')
    service.enqueue('telegram_text', {
        'order_id': order['id'], 'user_id': 7, 'delivery_kind': 'email',
        'email_count': 1, 'refund_eligible': True, 'text': 'ok',
    }, f'm3-ok:{order["id"]}')
    service.enqueue('telegram_text', {
        'order_id': order['id'], 'user_id': 7, 'delivery_kind': 'email',
        'email_count': 1, 'refund_eligible': True, 'text': 'fail',
    }, f'm3-fail:{order["id"]}')
    jobs = service.claim_outbox()
    doc = next(j for j in jobs if j['topic'] == 'telegram_document')
    ok_j = next(j for j in jobs if j['payload'].get('text') == 'ok')
    fail_j = next(j for j in jobs if j['payload'].get('text') == 'fail')
    service.finish_outbox(doc['id'], True, lease_token=doc['lease_token'])
    service.finish_outbox(ok_j['id'], True, lease_token=ok_j['lease_token'])
    service.finish_outbox(fail_j['id'], False, permanent_failure=True, lease_token=fail_j['lease_token'])

    row = service.get_order(7, order['id'])
    assert row['status'] == 'delivery_review'
    assert row['delivered_at'] is not None
    assert service.sales_report(all_time=True)['totals']['emails_delivered'] == 1


def test_c3_cross_platform_isolation_and_telegram_only_admin_bypass(service):
    service.ensure_user(42, 'Alice', platform='telegram')
    with pytest.raises(DomainError, match='another platform'):
        service.ensure_user(42, 'Eve', platform='web')
    kept = service.ensure_user(42, '', platform='telegram')
    assert kept['name'] == 'Alice'
    assert kept['platform'] == 'telegram'

    service.adjust_credit(1, 42, delta_units=100_000_000, reason='seed', request_key='c3-seed')
    service.import_emails(1, 'a@example.org\nb@example.org')
    with pytest.raises(DomainError, match='another platform'):
        service.purchase(42, 1, 'c3-bad-buy', platform='web')
    with pytest.raises(DomainError, match='another platform'):
        service.create_gateway_topup(
            42, gateway_order_id='gw-c3', order_ref='REF-C3', payment_method='BANK_TRANSFER',
            currency='THB', amount_satang=10000, credited_units=UNITS,
            expires_at=datetime.now(UTC) + timedelta(minutes=10), platform='web',
        )

    admin_svc = AppService(service.factory, admin_ids={77})
    admin_svc.ensure_user(77, 'Web User Matching Admin ID', platform='web')
    admin_svc.adjust_credit(1, 77, delta_units=100_000_000, reason='seed', request_key='c3-web-77')
    order = admin_svc.purchase(77, 1, 'c3-web-buy', platform='web')
    jobs = admin_svc.claim_outbox()
    assert any(j['topic'] == 'discord_order' and j['payload']['status'] == 'success' for j in jobs)
    admin_svc.refund_order(1, order['id'], 'refund web 77', 'c3-web-refund')
    jobs2 = admin_svc.claim_outbox()
    assert any(j['topic'] == 'discord_order' and j['payload']['status'] == 'refunded' for j in jobs2)


def test_c4_guest_checkout_locked_price_and_stock_exhaustion_review(service):
    service.import_emails(1, 'g1@example.org\ng2@example.org\ng3@example.org')
    exp = datetime.now(UTC) + timedelta(minutes=10)

    # Price increases before settlement -> locked_price_units still honored & balance is fresh (0)
    service.ensure_user(8_000_000_000_000_000_001, 'Guest 1', platform='web')
    service.create_gateway_topup(
        8_000_000_000_000_000_001, gateway_order_id='gw-lock-1', order_ref='GUEST-2-AAAA',
        payment_method='BANK_TRANSFER', currency='THB', amount_satang=2100,
        credited_units=60_000_000, expires_at=exp, platform='web',
        guest_quantity=2, locked_price_units=30_000_000, guest_token_hash='a' * 64,
    )
    service.set_price(1, 50_000_000, 'price hike')
    res = service.complete_gateway_topup('gw-lock-1')
    assert res['balance_units'] == 0
    assert service.get_stock() == 1
    assert service.get_gateway_topup('gw-lock-1')['fulfillment_status'] == 'fulfilled'

    # Stock exhausted before settlement -> needs_review + discord_order failure alert
    service.ensure_user(8_000_000_000_000_000_002, 'Guest 2', platform='web')
    service.create_gateway_topup(
        8_000_000_000_000_000_002, gateway_order_id='gw-oos-2', order_ref='GUEST-2-BBBB',
        payment_method='BANK_TRANSFER', currency='THB', amount_satang=3500,
        credited_units=100_000_000, expires_at=exp, platform='web',
        guest_quantity=2, locked_price_units=50_000_000, guest_token_hash='b' * 64,
    )
    res2 = service.complete_gateway_topup('gw-oos-2')
    assert res2['balance_units'] == 100_000_000
    assert service.get_gateway_topup('gw-oos-2')['fulfillment_status'] == 'needs_review'
    assert service.summary()['needs_review'] == 1
    jobs = service.claim_outbox()
    alert = next(j for j in jobs if j['dedupe_key'] == 'discord_guest_review:gw-oos-2')
    assert alert['topic'] == 'discord_order'
    assert alert['payload']['status'] == 'failed'
    assert 'manual review' in alert['payload']['failure_reason']


def test_h10_order_ref_immutable_and_h9_expire_and_limit_gateway_topups(service):
    service.ensure_user(55, 'Web User', platform='web')
    service.import_emails(1, 'e1@example.org\ne2@example.org')
    now = utcnow()
    service.create_gateway_topup(
        55, gateway_order_id='gw-immut', order_ref='WEB-55-ORIG',
        payment_method='BANK_TRANSFER', currency='THB', amount_satang=10000,
        credited_units=100_000_000, expires_at=now + timedelta(minutes=10), platform='web',
    )
    service.complete_gateway_topup('gw-immut', order_ref='GUEST-2-DEAD')
    assert service.get_gateway_topup('gw-immut')['order_ref'] == 'WEB-55-ORIG'
    assert service.get_stock() == 2

    for idx, delta_sec in enumerate((-600, -400, -60)):
        service.create_gateway_topup(
            55, gateway_order_id=f'gw-exp-{idx}', order_ref=f'REF-EXP-{idx}',
            payment_method='BANK_TRANSFER', currency='THB', amount_satang=10000,
            credited_units=UNITS, expires_at=now + timedelta(seconds=delta_sec), platform='web',
        )
    assert len(service.list_pending_gateway_topups(limit=2)) == 2
    assert service.expire_gateway_topups(now=now, grace_seconds=300) == 2
    assert len(service.list_pending_gateway_topups()) == 1


def test_h7_lock_order_user_before_topup_in_complete_bank_and_gateway(service):
    service.ensure_user(7, 'Lock User')
    bank_topup = service.create_bank_topup(7, 15_000)
    gw_topup = service.create_gateway_topup(
        7, gateway_order_id='gw-lock-order', order_ref='REF-LOCK-1',
        payment_method='BANK_TRANSFER', currency='THB', amount_satang=15000,
        credited_units=UNITS, expires_at=utcnow() + timedelta(minutes=10),
    )
    locks = []

    def capture(state):
        if getattr(state.statement, 'is_select', False):
            sql = str(state.statement.compile(dialect=postgresql.dialect()))
            if 'FOR UPDATE' in sql:
                locks.append(sql)

    event.listen(service.factory, 'do_orm_execute', capture)
    try:
        service.complete_bank_topup(
            7, bank_topup['id'], 'BANK-LOCK-1', bank_topup['expected_satang'],
            datetime.fromisoformat(bank_topup['created_at']) + timedelta(seconds=5),
        )
        user_idx = next(i for i, s in enumerate(locks) if 'FROM users' in s)
        bank_idx = next(i for i, s in enumerate(locks) if 'FROM bank_topup_requests' in s)
        assert user_idx < bank_idx

        locks.clear()
        service.complete_gateway_topup(gw_topup['gateway_order_id'])
        user_idx = next(i for i, s in enumerate(locks) if 'FROM users' in s)
        gw_idx = next(i for i, s in enumerate(locks) if 'FROM gateway_topups' in s)
        assert user_idx < gw_idx
    finally:
        event.remove(service.factory, 'do_orm_execute', capture)


def test_m5_m7_validation_and_integrity_error_conversion(service):
    service.ensure_user(7)
    exp = utcnow() + timedelta(minutes=10)
    with pytest.raises(DomainError):
        service.create_gateway_topup(
            7, gateway_order_id='gw-neg-u', order_ref='REF-N1', payment_method='USDT_BEP20',
            currency='USDT', amount_units=-1, credited_units=UNITS, expires_at=exp,
        )
    with pytest.raises(DomainError):
        service.create_gateway_topup(
            7, gateway_order_id='gw-neg-s', order_ref='REF-N2', payment_method='BANK_TRANSFER',
            currency='THB', amount_satang=0, credited_units=UNITS, expires_at=exp,
        )
    service.create_gateway_topup(
        7, gateway_order_id='gw-u1', order_ref='DUP-REF', payment_method='BANK_TRANSFER',
        currency='THB', amount_satang=10000, credited_units=UNITS, expires_at=exp,
    )
    with pytest.raises(DomainError):
        service.create_gateway_topup(
            7, gateway_order_id='gw-u2', order_ref='DUP-REF', payment_method='BANK_TRANSFER',
            currency='THB', amount_satang=10000, credited_units=UNITS, expires_at=exp,
        )


def test_h1_claim_outbox_prioritizes_telegram_over_discord(service):
    service.enqueue('discord_order', {'order_id': '1', 'status': 'success'}, 'd-1')
    service.enqueue('discord_topup', {'topup_id': '1'}, 'd-2')
    service.enqueue('telegram_order', {'order_id': '2'}, 't-1')
    service.enqueue('telegram_text', {'order_id': '2'}, 't-2')

    claimed = service.claim_outbox(limit=2)
    assert [row['topic'] for row in claimed] == ['telegram_order', 'telegram_text']
    remaining = service.claim_outbox(limit=2)
    assert [row['topic'] for row in remaining] == ['discord_order', 'discord_topup']


def test_h6_bounded_lists_dashboard_feeds_and_available_emails_by_ids(service):
    _seed_buyer(service, 7, balance=500_000_000, emails=6, platform='web')
    for i in range(6):
        service.purchase(7, 1, f'ord-{i}', platform='web')
    service.import_emails(1, 'avail1@example.org\navail2@example.org\navail3@example.org')
    avail = service.list_emails(status='available', limit=2)
    assert len(avail) == 2
    assert len(service.list_orders(limit=3)) == 3
    assert len(service.history(7, limit=2)['orders']) == 2

    all_ids = [row['id'] for row in service.list_emails(status='all')]
    by_ids = service.list_available_emails_by_ids(all_ids)
    assert len(by_ids) == 3
    assert all(row['status'] == 'available' for row in by_ids)

    feeds = service.dashboard_feeds()
    assert feeds['inventory'] == {'available': 3, 'allocated': 6, 'deleted': 0}
    assert len(feeds['recent_orders']) == 5
    assert len(feeds['daily_orders']) == 7
    assert feeds['daily_orders'][-1]['qty'] == 6


def test_h11_bank_payment_needs_review_listed_and_reviewable(service, caplog):
    service.ensure_user(7, 'Bank User')
    service.ensure_user(8, 'Other User')
    topup = service.create_bank_topup(7, 15_000)
    late = datetime.fromisoformat(topup['expires_at']) + timedelta(seconds=10)
    with caplog.at_level('WARNING', logger='team_mail_bot.core'):
        res = service.complete_bank_topup(7, topup['id'], 'SCB-REVIEW-1', topup['expected_satang'], late)
        service.record_payment('BIN-REVIEW-1', 12345, 'USDT', late)
    assert res['status'] == 'needs_review'
    assert 'Bank payment requires manual review' in caplog.text
    assert 'Binance payment requires manual review' in caplog.text

    payments = service.list_payments()
    bank_row = next(p for p in payments if p['transaction_id'] == 'SCB-REVIEW-1')
    expected_keys = {'transaction_id', 'amount_units', 'currency', 'receiver_id',
                     'order_type', 'occurred_at', 'status', 'topup_id'}
    assert set(bank_row.keys()) == expected_keys
    assert bank_row['status'] == 'needs_review'

    with pytest.raises(DomainError, match='another user'):
        service.review_payment(1, 'SCB-REVIEW-1', 8, 'wrong owner', 'rk-wrong')
    approved = service.review_payment(1, 'SCB-REVIEW-1', 7, 'verified slip', 'rk-ok')
    assert approved['status'] == 'paid'
    assert approved['balance_units'] == topup['credited_units']
    assert service.review_payment(1, 'SCB-REVIEW-1', 7, 'retry', 'rk-ok2') == approved
    assert service.get_bank_topup(7, topup['id'])['status'] == 'paid'


def test_h12_release_slip_verification_frees_hash_and_quota(service):
    service.ensure_user(7, 'Slip User')
    now = datetime.fromisoformat('2026-10-22T17:00:00+00:00')
    for slot in range(1, 6):
        assert service.reserve_slip_verification(7, f'{slot:064x}', now) == slot
    assert service.release_slip_verification(7, f'{5:064x}') is True
    assert service.release_slip_verification(7, f'{5:064x}') is False
    assert service.reserve_slip_verification(7, f'{5:064x}', now) == 5


def test_m6_summary_is_read_only_and_excludes_failed_refunded_sales(service):
    _seed_buyer(service, 7, balance=200_000_000, emails=3, platform='web')
    o1 = service.purchase(7, 1, 'm6-ok', platform='web')
    o2 = service.purchase(7, 1, 'm6-ref', platform='web')
    service.refund_order(1, o2['id'], 'refund', 'm6-rk')

    writes = []
    engine = service.factory.kw['bind']

    def capture(conn, cursor, statement, params, context, executemany):
        verb = statement.lstrip().split(' ', 1)[0].upper()
        if verb in ('INSERT', 'UPDATE', 'DELETE'):
            writes.append(statement)

    event.listen(engine, 'before_cursor_execute', capture)
    try:
        snap = service.summary()
    finally:
        event.remove(engine, 'before_cursor_execute', capture)
    assert writes == []
    assert type(snap['total_sales_units']) is int
    assert snap['total_sales_units'] == o1['total_units']


def test_m13_request_order_resend_capped_at_five(service):
    _seed_buyer(service, 7, balance=100_000_000, emails=1)
    order = service.purchase(7, 1, 'm13-buy')
    parent, = service.claim_outbox()
    service.finish_outbox(parent['id'], True, lease_token=parent['lease_token'])
    service.enqueue('telegram_text', {
        'order_id': order['id'], 'user_id': 7, 'delivery_kind': 'email',
        'email_count': 1, 'refund_eligible': True, 'text': 'ok',
    }, f'm13-email:{order["id"]}')
    part, = service.claim_outbox()
    service.finish_outbox(part['id'], True, lease_token=part['lease_token'])
    assert service.get_order(7, order['id'])['status'] == 'delivered'

    for i in range(5):
        service.request_order_resend(7, order['id'], f'rs-{i}')
        for job in service.claim_outbox():
            service.finish_outbox(job['id'], True, lease_token=job['lease_token'])

    with pytest.raises(DomainError):
        service.request_order_resend(7, order['id'], 'rs-6')


def test_dashboard_daily_orders_and_partial_report_compile_cleanly_for_postgres(service):
    import psycopg._queries as qmod
    from sqlalchemy.dialects.postgresql import psycopg as pg_psycopg

    pg_dialect = pg_psycopg.dialect()
    start_utc = datetime(2026, 12, 9, 17, 0, tzinfo=UTC)
    compiled = _dashboard_daily_orders_query(start_utc, 'postgresql').compile(dialect=pg_dialect)
    sql = str(compiled)
    assert "SELECT date(timezone('Asia/Bangkok', orders.created_at)) AS report_day" in sql
    assert "GROUP BY date(timezone('Asia/Bangkok', orders.created_at))" in sql
    assert not any(key.startswith('timezone_') for key in compiled.params)

    with service.factory() as session:
        partial_compiled = _report_partial_delivery_query(
            session, None, None, limit=31, dialect='postgresql',
        ).compile(dialect=pg_dialect)
    wire_sql, *_ = qmod._query2pg_nocache(str(partial_compiled).encode('utf-8'), 'utf-8')
    wire_text = wire_sql.decode('utf-8')
    assert 'SELECT date(timezone($1::VARCHAR, orders.delivered_at))' in wire_text
    assert 'GROUP BY date(timezone($1::VARCHAR, orders.delivered_at))' in wire_text

