"""Transactional application boundary shared by Telegram, web and workers."""
import logging
import re
import secrets
from datetime import UTC, date, datetime, time, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import String, case, cast, func, literal, literal_column, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError

from .models import (
    AmountLease,
    Audit,
    BankPayment,
    BankTopup,
    Checkpoint,
    Email,
    GatewayTopup,
    Ledger,
    Order,
    OrderItem,
    Outbox,
    Payment,
    Setting,
    SlipVerificationAttempt,
    Topup,
    User,
)

UNITS = 100_000_000
LOG = logging.getLogger(__name__)
MAX_UNITS = 9_000_000_000_000_000
BANK_RATE_SATANG = 3_450
MAX_BANK_RATE_SATANG = 1_000_000_000
VALID_PLATFORMS = ('telegram', 'discord', 'web')

def validate_platform(value):
    if not isinstance(value, str) or value not in VALID_PLATFORMS:
        raise DomainError('Invalid platform')
    return value


def _validate_limit(limit):
    if limit is not None and (type(limit) is not int or not 1 <= limit <= 10_000):
        raise DomainError('Invalid query limit')
    return limit

class DomainError(Exception):
    """A safe, user-visible validation or business rule failure."""

def utcnow():
    return datetime.now(UTC)

def aware(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)

def dto(row):
    return {column.name: (aware(value).isoformat() if isinstance(value := getattr(row, column.name), datetime) else value)
            for column in row.__table__.columns}

def insert_once(session, model, values, key):
    dialect_insert = pg_insert if session.bind.dialect.name == 'postgresql' else sqlite_insert
    statement = dialect_insert(model).values(**values).on_conflict_do_nothing(index_elements=[key]).returning(getattr(model, key))
    return session.execute(statement).first() is not None

def positive_id(value):
    if type(value) is not int or not 0 < value < 2**63:
        raise DomainError('Invalid user ID')

def money(value, positive=False):
    if type(value) is not int or abs(value) > MAX_UNITS or (positive and value <= 0):
        raise DomainError('Invalid amount')

def bank_satang_to_units(satang, rate_satang=BANK_RATE_SATANG):
    if type(satang) is not int or not 0 < satang <= 1_000_000_000:
        raise DomainError('Invalid bank transfer amount')
    if type(rate_satang) is not int or not 0 < rate_satang <= MAX_BANK_RATE_SATANG:
        raise DomainError('Invalid bank credit rate')
    quotient, remainder = divmod(satang * UNITS, rate_satang)
    units = quotient + (1 if remainder * 2 >= rate_satang else 0)
    money(units, True)
    return units

def request_key(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 120:
        raise DomainError('Invalid request key')

def reason_text(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 500:
        raise DomainError('A reason is required (maximum 500 characters)')

def actor_text(value):
    if type(value) is int and 0 < value < 2**63:
        return str(value)
    if isinstance(value, str) and value.startswith('web:') and 4 < len(value) <= 160:
        return value
    raise DomainError('Invalid administrator identity')

def _report_daily_query(model, timestamp, dialect, metrics, *, limit):
    if dialect == 'postgresql':
        day_expression = func.date(func.timezone('Asia/Bangkok', timestamp))
    else:
        day_expression = func.date(timestamp, '+7 hours')
    return (select(day_expression.label('report_day'),
                   *[func.coalesce(func.sum(expression), 0) for expression in metrics])
            .select_from(model)
            .group_by(day_expression)
            .order_by(day_expression.desc())
            .limit(limit))


def _partial_email_jobs():
    order_id_expression = Outbox.payload['order_id'].as_string()
    return (select(order_id_expression.label('order_id'),
                   func.sum(case((Outbox.status == 'done',
                                  Outbox.payload['email_count'].as_integer()), else_=0))
                   .label('delivered_count'))
            .where(Outbox.topic == 'telegram_text',
                   Outbox.payload['delivery_kind'].as_string() == 'email',
                   Outbox.payload['refund_eligible'].as_boolean().is_(True))
            .group_by(order_id_expression).subquery())


def _dashboard_daily_orders_query(start_utc, dialect):
    day_expr = (func.date(func.timezone(literal_column("'Asia/Bangkok'"), Order.created_at))
                if dialect == 'postgresql'
                else func.date(Order.created_at, '+7 hours'))
    return (select(day_expr.label('report_day'), func.coalesce(func.sum(Order.quantity), 0))
            .where(Order.status != 'refunded', Order.created_at >= start_utc)
            .group_by(day_expr))


def _report_partial_delivery_query(session, start_utc, end_utc, *, limit, dialect=None):
    timestamp = Order.delivered_at
    day_expression = (func.date(func.timezone('Asia/Bangkok', timestamp))
                      if (dialect or session.bind.dialect.name) == 'postgresql'
                      else func.date(timestamp, '+7 hours'))
    email_jobs = _partial_email_jobs()
    query = (select(day_expression.label('report_day'),
                    func.coalesce(func.sum(email_jobs.c.delivered_count), 0),
                    func.coalesce(func.sum(Order.total_units), 0))
             .select_from(Order).join(email_jobs, email_jobs.c.order_id == Order.id)
             .where(Order.status.in_(('partial_failed', 'delivery_review')),
                    Order.delivered_at.is_not(None)))
    if start_utc is not None:
        query = query.where(Order.delivered_at >= start_utc, Order.delivered_at < end_utc)
    return query.group_by(day_expression).order_by(day_expression.desc()).limit(limit)


def _sum_daily_rows(rows, metric_count: int) -> tuple[int, ...]:
    return tuple(sum(int(row[i + 1] or 0) for row in rows) for i in range(metric_count))


def _report_bounds(column, start_utc, end_utc):
    clauses = [column.is_not(None)]
    if start_utc is not None:
        clauses.extend((column >= start_utc, column < end_utc))
    return clauses


def _aggregate_report(session, model, timestamp, conditions, metrics, *,
                      start_utc, end_utc, all_time: bool, joined=None):
    clauses = [*conditions, *_report_bounds(timestamp, start_utc, end_utc)]
    grouped_query = _report_daily_query(
        model, timestamp, session.bind.dialect.name, metrics,
        limit=31 if all_time else 367)
    if joined is not None:
        grouped_query = grouped_query.join(*joined)
    rows = session.execute(grouped_query.where(*clauses)).all()
    if all_time and len(rows) > 30:
        total_query = select(*[func.coalesce(func.sum(expr), 0) for expr in metrics]).select_from(model)
        if joined is not None:
            total_query = total_query.join(*joined)
        return tuple(session.execute(total_query.where(*clauses)).one()), rows
    return _sum_daily_rows(rows, len(metrics)), rows


def _aggregate_partial_deliveries(session, start_utc, end_utc, *, all_time: bool):
    rows = session.execute(_report_partial_delivery_query(
        session, start_utc, end_utc, limit=31 if all_time else 367)).all()
    if all_time and len(rows) > 30:
        partial_jobs = _partial_email_jobs()
        clauses = [Order.status.in_(('partial_failed', 'delivery_review')),
                   *_report_bounds(Order.delivered_at, start_utc, end_utc)]
        total_row = session.execute(select(
            func.coalesce(func.sum(partial_jobs.c.delivered_count), 0),
            func.coalesce(func.sum(Order.total_units), 0),
        ).select_from(Order).join(partial_jobs, partial_jobs.c.order_id == Order.id).where(*clauses)).one()
        return tuple(total_row), rows
    return _sum_daily_rows(rows, 2), rows


def _merge_report_days(daily: dict, zeros: dict, rows, value_keys, *, additive: bool = False) -> None:
    for row in rows:
        day = date.fromisoformat(row[0]) if isinstance(row[0], str) else row[0]
        values = daily.setdefault(day, dict(zeros))
        updates = dict(zip(value_keys, (int(value or 0) for value in row[1:]), strict=True))
        if additive:
            for key, value in updates.items():
                values[key] += value
        else:
            values.update(updates)


def _resolve_report_bounds(start_date, end_date, all_time):
    if type(all_time) is not bool:
        raise DomainError('Invalid report range')
    if all_time:
        if start_date is not None or end_date is not None:
            raise DomainError('All-time report cannot include date bounds')
        return None, None
    if (not isinstance(start_date, date) or isinstance(start_date, datetime)
            or not isinstance(end_date, date) or isinstance(end_date, datetime)
            or start_date > end_date or (end_date - start_date).days >= 366):
        raise DomainError('Invalid report date range')
    bangkok = ZoneInfo('Asia/Bangkok')
    start_utc = datetime.combine(start_date, time.min, bangkok).astimezone(UTC)
    end_utc = datetime.combine(end_date + timedelta(days=1), time.min, bangkok).astimezone(UTC)
    return start_utc, end_utc


def _fetch_sales_aggregates(session, start_utc, end_utc, *, all_time: bool):
    kw = {'start_utc': start_utc, 'end_utc': end_utc, 'all_time': all_time}
    order = _aggregate_report(
        session, Order, Order.delivered_at, [Order.status.in_(('delivered', 'refunded'))],
        (Order.quantity, Order.total_units), **kw)
    partial = _aggregate_partial_deliveries(session, start_utc, end_utc, all_time=all_time)
    refund = _aggregate_report(
        session, Ledger, Ledger.created_at,
        [or_(Ledger.reference.like('refund:%'), Ledger.reference.like('delivery-refund:%')),
         Ledger.delta_units > 0], (Ledger.delta_units,), **kw)
    sales_refund = _aggregate_report(
        session, Ledger, Ledger.created_at,
        [or_(Ledger.reference.like('refund:%'), Ledger.reference.like('delivery-refund:%')),
         Ledger.delta_units > 0, Order.delivered_at.is_not(None)], (Ledger.delta_units,),
        joined=(Order, or_(Ledger.reference == (literal('refund:') + Order.id),
            Ledger.reference.like(literal('delivery-refund:') + Order.id + literal(':%')))), **kw)
    binance = _aggregate_report(
        session, Payment, Payment.occurred_at, [Payment.status == 'paid', Payment.currency == 'USDT'],
        (Payment.amount_units, Payment.amount_units), **kw)
    bank = _aggregate_report(
        session, BankPayment, BankPayment.occurred_at, [BankPayment.status == 'paid', BankTopup.status == 'paid'],
        (BankPayment.amount_satang, BankTopup.credited_units),
        joined=(BankTopup, BankPayment.topup_id == BankTopup.id), **kw)
    gateway = _aggregate_report(
        session, GatewayTopup, GatewayTopup.paid_at,
        [GatewayTopup.status == 'paid', GatewayTopup.currency.in_(('USDT', 'THB'))],
        (case((GatewayTopup.currency == 'USDT', GatewayTopup.amount_units), else_=0),
         case((GatewayTopup.currency == 'USDT', GatewayTopup.credited_units), else_=0),
         case((GatewayTopup.currency == 'THB', func.coalesce(GatewayTopup.amount_satang, 0)), else_=0),
         case((GatewayTopup.currency == 'THB', GatewayTopup.credited_units), else_=0)), **kw)
    return order, partial, refund, sales_refund, binance, bank, gateway


def _finalize_report_days(daily: dict, zeros: dict, raw_groups, *,
                          all_time: bool, start_date, end_date):
    if all_time:
        truncated = len(daily) > 30 or any(len(rows) > 30 for rows in raw_groups)
        daily_rows = [
            {'date': day, **values,
             'credits_net_units': values['credits_sold_units'] - values['credits_refunded_sales_units']}
            for day, values in sorted(daily.items())[-30:]
        ]
        return daily_rows, truncated
    daily_rows = []
    current = start_date
    while current <= end_date:
        values = daily.get(current, dict(zeros))
        daily_rows.append({
            'date': current, **values,
            'credits_net_units': values['credits_sold_units'] - values['credits_refunded_sales_units'],
        })
        current += timedelta(days=1)
    return daily_rows, False

class AppService:
    def __init__(self, session_factory, *, price_units=30_000_000, precision=4,
                 topup_ttl_seconds=480, max_order_quantity=1000, topup_daily_limit=3,
                 topup_cooldown_seconds=60, outbox_lease_seconds=300, admin_ids=()):
        money(price_units, True)
        if precision not in (3, 4) or not 30 <= topup_ttl_seconds <= 3600:
            raise ValueError('Invalid topup configuration')
        if type(max_order_quantity) is not int or not 1 <= max_order_quantity <= 10000:
            raise ValueError('Invalid order limit')
        if type(topup_daily_limit) is not int or not 1 <= topup_daily_limit <= 100:
            raise ValueError('Invalid topup issuance limit')
        if type(topup_cooldown_seconds) is not int or not 0 <= topup_cooldown_seconds <= 3600:
            raise ValueError('Invalid topup cooldown')
        if type(outbox_lease_seconds) is not int or not 30 <= outbox_lease_seconds <= 3600:
            raise ValueError('Invalid outbox lease duration')
        self.factory = session_factory
        self.price_units = price_units
        self.precision = precision
        self.topup_ttl_seconds = topup_ttl_seconds
        self.max_order_quantity = max_order_quantity
        self.topup_daily_limit = topup_daily_limit
        self.topup_cooldown_seconds = topup_cooldown_seconds
        self.outbox_lease_seconds = outbox_lease_seconds
        self.admin_ids = frozenset(admin_ids)

    def _user(self, session, user_id, lock=False):
        positive_id(user_id)
        statement = select(User).where(User.id == user_id)
        row = session.scalar(statement.with_for_update() if lock else statement)
        if row is None:
            raise DomainError('User not found; send /start first')
        return row

    def _is_telegram_admin(self, user):
        return (user.platform or 'telegram') == 'telegram' and user.id in self.admin_ids

    def _read_price(self, session):
        row = session.get(Setting, 'price_units')
        return row.value if row is not None else self.price_units

    def _read_bank_rate(self, session):
        row = session.get(Setting, 'bank_rate_satang')
        value = row.value if row is not None else BANK_RATE_SATANG
        if type(value) is not int or not 0 < value <= MAX_BANK_RATE_SATANG:
            raise DomainError('Invalid bank credit rate setting')
        return value

    def ensure_user(self, user_id, name='', platform='telegram'):
        positive_id(user_id)
        platform = validate_platform(platform)
        if not isinstance(name, str):
            raise DomainError('Invalid display name')
        with self.factory.begin() as session:
            insert_once(session, User, {'id': user_id, 'platform': platform, 'name': name[:256], 'balance_units': 0}, 'id')
            user = self._user(session, user_id, True)
            if (user.platform or 'telegram') != platform:
                raise DomainError('User ID belongs to another platform')
            if name or user.name == '':
                user.name = name[:256]
            return dto(user)

    def get_user(self, user_id):
        with self.factory() as session:
            return dto(self._user(session, user_id))

    def list_users(self, query='', platform='all', limit=None):
        _validate_limit(limit)
        with self.factory() as session:
            statement = select(User).order_by(User.id)
            if platform in VALID_PLATFORMS:
                statement = statement.where(User.platform == platform)
            if query:
                search = str(query)
                statement = statement.where(or_(cast(User.id, String).icontains(search, autoescape=True),
                                                User.name.icontains(search, autoescape=True)))
            if limit is not None:
                statement = statement.limit(limit)
            return [dto(row) for row in session.scalars(statement)]

    def summary(self):
        with self.factory() as session:
            sc = lambda expr, *clauses: select(expr).where(*clauses).scalar_subquery()
            row = session.execute(select(
                sc(func.count(User.id)),
                sc(func.count(Email.id), Email.status == 'available'),
                sc(func.count(Order.id)),
                sc(func.coalesce(func.sum(Order.total_units), 0), Order.status.not_in(('failed', 'refunded'))),
                sc(func.count(Payment.transaction_id), Payment.status == 'paid'),
                sc(func.count(Payment.transaction_id), Payment.status == 'needs_review'),
                sc(func.coalesce(func.sum(Payment.amount_units), 0), Payment.status == 'paid'),
                sc(func.count(BankPayment.trans_ref), BankPayment.status == 'paid'),
                sc(func.count(BankPayment.trans_ref), BankPayment.status == 'needs_review'),
                sc(func.coalesce(func.sum(BankTopup.credited_units), 0), BankTopup.status == 'paid'),
                sc(func.count(GatewayTopup.id), GatewayTopup.status == 'paid'),
                sc(func.count(GatewayTopup.id), GatewayTopup.fulfillment_status == 'needs_review'),
                sc(func.coalesce(func.sum(GatewayTopup.credited_units), 0), GatewayTopup.status == 'paid'),
                sc(func.count(Outbox.id), Outbox.status.in_(('pending', 'processing'))),
            )).one()
            cfg = dict(session.execute(
                select(Setting.name, Setting.value).where(Setting.name.in_(('price_units', 'bank_rate_satang')))
            ).all())
            bank_rate = cfg.get('bank_rate_satang', BANK_RATE_SATANG)
            if type(bank_rate) is not int or not 0 < bank_rate <= MAX_BANK_RATE_SATANG:
                raise DomainError('Invalid bank credit rate setting')
            return {
                'users': int(row[0] or 0),
                'available_emails': int(row[1] or 0),
                'orders': int(row[2] or 0),
                'successful_topups': int(row[4] or 0) + int(row[7] or 0) + int(row[10] or 0),
                'needs_review': int(row[5] or 0) + int(row[8] or 0) + int(row[11] or 0),
                'pending_outbox': int(row[13] or 0),
                'total_sales_units': int(row[3] or 0),
                'total_topup_units': int(row[6] or 0) + int(row[9] or 0) + int(row[12] or 0),
                'price_units': cfg.get('price_units', self.price_units),
                'bank_rate_satang': bank_rate,
            }

    def dashboard_feeds(self):
        bangkok = ZoneInfo('Asia/Bangkok')
        today_th = utcnow().astimezone(bangkok).date()
        days = [today_th - timedelta(days=i) for i in range(6, -1, -1)]
        start_utc = datetime.combine(days[0], time.min, bangkok).astimezone(UTC)
        with self.factory() as session:
            inv_rows = session.execute(select(Email.status, func.count()).group_by(Email.status)).all()
            inv_map = {status: int(cnt or 0) for status, cnt in inv_rows}
            counts = session.execute(select(
                select(func.count(BankTopup.id)).scalar_subquery(),
                select(func.count(GatewayTopup.id)).where(GatewayTopup.payment_method != 'USDT_BEP20').scalar_subquery(),
                select(func.count(Topup.id)).scalar_subquery(),
                select(func.count(GatewayTopup.id)).where(GatewayTopup.payment_method == 'USDT_BEP20').scalar_subquery(),
            )).one()
            daily_rows = session.execute(
                _dashboard_daily_orders_query(start_utc, session.bind.dialect.name)
            ).all()
            qty_by_day = {
                (date.fromisoformat(r[0]) if isinstance(r[0], str) else r[0]): int(r[1] or 0)
                for r in daily_rows if r[0] is not None
            }
            recent_orders = [dto(r) for r in session.scalars(select(Order).order_by(Order.created_at.desc()).limit(5))]
            return {
                'inventory': {
                    'available': inv_map.get('available', 0),
                    'allocated': inv_map.get('allocated', 0),
                    'deleted': inv_map.get('deleted', 0),
                },
                'provider_counts': {
                    'bank_count': int(counts[0] or 0) + int(counts[1] or 0),
                    'binance_count': int(counts[2] or 0) + int(counts[3] or 0),
                },
                'daily_orders': [
                    {'date': d.isoformat(), 'label': d.strftime('%d/%m'), 'qty': qty_by_day.get(d, 0)}
                    for d in days
                ],
                'recent_orders': recent_orders,
                'recent_topups': self._topup_rows(session, limit=5),
            }

    def sales_report(self, start_date=None, end_date=None, *, all_time=False):
        start_utc, end_utc = _resolve_report_bounds(start_date, end_date, all_time)
        zeros = {
            'emails_delivered': 0, 'credits_sold_units': 0, 'credits_refunded_units': 0,
            'credits_refunded_sales_units': 0, 'credits_net_units': 0,
            'binance_received_units': 0, 'binance_credits_units': 0,
            'bank_received_satang': 0, 'bank_credits_units': 0,
        }
        with self.factory() as session:
            (order_t, order_d), (part_t, part_d), (ref_t, ref_d), (sref_t, sref_d), (
                bin_t, bin_d), (bank_t, bank_d), (gw_t, gw_d) = _fetch_sales_aggregates(
                    session, start_utc, end_utc, all_time=all_time)

        totals = {
            'emails_delivered': int(order_t[0] or 0) + int(part_t[0] or 0),
            'credits_sold_units': int(order_t[1] or 0) + int(part_t[1] or 0),
            'credits_refunded_units': int(ref_t[0] or 0),
            'credits_refunded_sales_units': int(sref_t[0] or 0),
            'binance_received_units': int(bin_t[0] or 0) + int(gw_t[0] or 0),
            'binance_credits_units': int(bin_t[1] or 0) + int(gw_t[1] or 0),
            'bank_received_satang': int(bank_t[0] or 0) + int(gw_t[2] or 0),
            'bank_credits_units': int(bank_t[1] or 0) + int(gw_t[3] or 0),
        }
        totals['credits_net_units'] = totals['credits_sold_units'] - totals['credits_refunded_sales_units']
        daily = {}
        _merge_report_days(daily, zeros, order_d, ('emails_delivered', 'credits_sold_units'))
        _merge_report_days(daily, zeros, part_d, ('emails_delivered', 'credits_sold_units'), additive=True)
        _merge_report_days(daily, zeros, ref_d, ('credits_refunded_units',))
        _merge_report_days(daily, zeros, sref_d, ('credits_refunded_sales_units',))
        _merge_report_days(daily, zeros, bin_d, ('binance_received_units', 'binance_credits_units'))
        _merge_report_days(daily, zeros, bank_d, ('bank_received_satang', 'bank_credits_units'))
        _merge_report_days(
            daily, zeros, gw_d,
            ('binance_received_units', 'binance_credits_units', 'bank_received_satang', 'bank_credits_units'),
            additive=True,
        )
        daily_rows, truncated = _finalize_report_days(
            daily, zeros, (order_d, part_d, ref_d, bin_d, bank_d, gw_d),
            all_time=all_time, start_date=start_date, end_date=end_date)
        return {'all_time': all_time, 'start_date': start_date, 'end_date': end_date,
                'daily': daily_rows, 'daily_truncated': truncated, 'totals': totals}

    def _price(self, session, lock=False, *, shared_lock=False):
        insert_once(session, Setting, {'name': 'price_units', 'value': self.price_units}, 'name')
        query = select(Setting).where(Setting.name == 'price_units')
        row = session.scalar(query.with_for_update(read=shared_lock) if lock or shared_lock else query)
        return row.value

    def get_price(self):
        with self.factory.begin() as session:
            return self._price(session)

    def get_stock(self):
        with self.factory() as session:
            return session.scalar(select(func.count()).select_from(Email).where(Email.status == 'available'))

    def set_price(self, actor_id, price_units, reason):
        actor_id = actor_text(actor_id)
        money(price_units, True)
        reason_text(reason)
        with self.factory.begin() as session:
            self._price(session, True)
            row = session.get(Setting, 'price_units')
            before = row.value
            row.value = price_units
            session.add(Audit(actor_id=actor_id, action='set_price', details={
                'before_units': before, 'price_units': price_units, 'reason': reason}))
            return {'price_units': price_units}

    def _bank_rate(self, session, lock=False, *, shared_lock=False):
        insert_once(session, Setting, {'name': 'bank_rate_satang', 'value': BANK_RATE_SATANG}, 'name')
        query = select(Setting).where(Setting.name == 'bank_rate_satang')
        row = session.scalar(query.with_for_update(read=shared_lock) if lock or shared_lock else query)
        if type(row.value) is not int or not 0 < row.value <= MAX_BANK_RATE_SATANG:
            raise DomainError('Invalid bank credit rate setting')
        return row.value

    def get_bank_rate_satang(self):
        with self.factory.begin() as session:
            return self._bank_rate(session)

    def set_bank_rate(self, actor_id, rate_satang, reason):
        actor_id = actor_text(actor_id)
        if type(rate_satang) is not int or not 0 < rate_satang <= MAX_BANK_RATE_SATANG:
            raise DomainError('Invalid bank credit rate')
        reason_text(reason)
        with self.factory.begin() as session:
            self._bank_rate(session, True)
            row = session.get(Setting, 'bank_rate_satang')
            before = row.value
            row.value = rate_satang
            session.add(Audit(actor_id=actor_id, action='set_bank_rate', details={
                'before_satang': before, 'bank_rate_satang': rate_satang, 'reason': reason}))
            return {'bank_rate_satang': rate_satang}

    def preview_import(self, text):
        if not isinstance(text, str) or len(text.encode('utf-8')) > 2_000_000:
            raise DomainError('Import too large (maximum 2 MB)')
        valid, seen, invalid, duplicates = [], set(), 0, 0
        for line in text.splitlines():
            line = line.strip()
            if not line or re.fullmatch(r'\d+[.)]?', line):
                continue
            candidate = re.sub(r'^\d+[.)]\s*', '', line).split('|', 1)[0].strip()
            if len(candidate) > 254 or not re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{}~-]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.[A-Za-z]{2,63}", candidate):
                invalid += 1
                continue
            local, domain = candidate.rsplit('@', 1)
            if len(local) > 64 or local.startswith('.') or local.endswith('.') or '..' in candidate or any(len(x) > 63 or x.startswith('-') or x.endswith('-') for x in domain.split('.')):
                invalid += 1
                continue
            email = local + '@' + domain.lower()
            if email in seen:
                duplicates += 1
            else:
                valid.append(email)
                seen.add(email)
        if len(valid) > 10000:
            raise DomainError('Maximum 10000 emails per import')
        with self.factory() as session:
            existing = set(session.scalars(select(Email.email).where(Email.email.in_(valid)))) if valid else set()
        return {'valid': [email for email in valid if email not in existing],
                'invalid': invalid, 'duplicates': duplicates + len(existing)}

    def import_emails(self, actor_id, text):
        actor_id = actor_text(actor_id)
        preview = self.preview_import(text)
        added = 0
        with self.factory.begin() as session:
            dialect_insert = pg_insert if session.bind.dialect.name == 'postgresql' else sqlite_insert
            for start in range(0, len(preview['valid']), 400):
                values = [{'email': email, 'status': 'available'} for email in preview['valid'][start:start + 400]]
                statement = dialect_insert(Email).values(values).on_conflict_do_nothing(
                    index_elements=[Email.email]).returning(Email.id)
                added += len(session.scalars(statement).all())
            result = {'added': added, 'duplicate': preview['duplicates'] + len(preview['valid']) - added, 'invalid': preview['invalid']}
            session.add(Audit(actor_id=actor_id, action='import_emails', details=result))
        return result

    def list_emails(self, status='available', query='', limit=None):
        _validate_limit(limit)
        if status == 'sold':
            status = 'allocated'
        if status not in ('available', 'allocated', 'deleted', 'all'):
            raise DomainError('Invalid inventory status')
        with self.factory() as session:
            statement = select(Email).order_by(Email.id.desc())
            if status != 'all':
                statement = statement.where(Email.status == status)
            if query:
                statement = statement.where(Email.email.icontains(str(query), autoescape=True))
            if limit is not None:
                statement = statement.limit(limit)
            return [dto(row) for row in session.scalars(statement)]

    def list_available_emails_by_ids(self, ids):
        if (not isinstance(ids, list) or len(ids) > 500
                or any(type(value) is not int or not 0 < value < 2**63 for value in ids)):
            raise DomainError('Invalid email ID list')
        if not ids:
            return []
        unique_ids = sorted(set(ids))
        with self.factory() as session:
            rows = session.scalars(select(Email).where(
                Email.id.in_(unique_ids), Email.status == 'available').order_by(Email.id.desc()))
            return [dto(row) for row in rows]

    def delete_email(self, actor_id, email_id, reason):
        actor_id = actor_text(actor_id)
        reason_text(reason)
        with self.factory.begin() as session:
            row = session.scalar(select(Email).where(Email.id == email_id).with_for_update())
            if row is None or row.status != 'available':
                raise DomainError('Only available emails can be deleted')
            row.status = 'deleted'
            session.add(Audit(actor_id=actor_id, action='delete_email', details={'email_id': email_id, 'reason': reason}))
            return dto(row)

    def delete_emails(self, actor_id, email_ids, reason):
        actor_id = actor_text(actor_id)
        reason_text(reason)
        if (not isinstance(email_ids, list) or not 1 <= len(email_ids) <= 500
                or any(type(value) is not int or not 0 < value < 2**63 for value in email_ids)):
            raise DomainError('Choose between 1 and 500 valid email IDs')
        identifiers = sorted(set(email_ids))
        with self.factory.begin() as session:
            rows = list(session.scalars(select(Email).where(Email.id.in_(identifiers))
                                        .order_by(Email.id).with_for_update()))
            if len(rows) != len(identifiers) or any(row.status != 'available' for row in rows):
                raise DomainError('All selected emails must exist and be available')
            for row in rows:
                row.status = 'deleted'
            session.add(Audit(actor_id=actor_id, action='delete_emails', details={
                'email_ids': identifiers, 'reason': reason, 'deleted': len(rows)}))
            return {'deleted': len(rows)}

    def _ledger(self, session, user, delta, reference, reason, actor_id=None):
        new_balance = user.balance_units + delta
        if not 0 <= new_balance <= MAX_UNITS:
            raise DomainError('Insufficient credit or balance exceeds limit')
        session.add(Ledger(user_id=user.id, delta_units=delta, before_units=user.balance_units,
                           after_units=new_balance, actor_id=actor_id, reason=reason, reference=reference))
        user.balance_units = new_balance

    def adjust_credit(self, actor_id, user_id, delta_units=None, target_units=None, reason='', request_key='', expected_balance_units=None):
        actor_id = actor_text(actor_id)
        reason_text(reason)
        globals()['request_key'](request_key)
        if (delta_units is None) == (target_units is None):
            raise DomainError('Specify either a delta or a target')
        money(delta_units if delta_units is not None else target_units)
        reference = 'admin:' + request_key
        with self.factory.begin() as session:
            user = self._user(session, user_id, True)
            previous = session.scalar(select(Ledger).where(Ledger.reference == reference))
            if previous:
                if previous.user_id != user_id or previous.actor_id != actor_id:
                    raise DomainError('Request key already used')
                return {'id': previous.id, 'user_id': user_id, 'balance_units': previous.after_units, 'delta_units': previous.delta_units}
            if expected_balance_units is not None and expected_balance_units != user.balance_units:
                raise DomainError('Balance changed; review and confirm again')
            delta = delta_units if delta_units is not None else target_units - user.balance_units
            try:
                with session.begin_nested():
                    self._ledger(session, user, delta, reference, reason, actor_id)
                    session.add(Audit(actor_id=actor_id, action='adjust_credit', details={'user_id': user_id, 'delta_units': delta, 'reason': reason}))
                    session.flush()
            except IntegrityError:
                raise DomainError('Request key already used') from None
            row = session.scalar(select(Ledger).where(Ledger.reference == reference))
            return {'id': row.id, 'user_id': user_id, 'balance_units': user.balance_units, 'delta_units': delta}

    def list_audit(self, limit=500):
        _validate_limit(limit)
        with self.factory() as session:
            statement = select(Audit).order_by(Audit.id.desc())
            if limit is not None:
                statement = statement.limit(limit)
            return [dto(row) for row in session.scalars(statement)]

    def _order(self, session, order):
        emails = session.scalars(select(Email.email).join(OrderItem, OrderItem.email_id == Email.id)
                                 .where(OrderItem.order_id == order.id).order_by(OrderItem.id)).all()
        return {**dto(order), 'emails': list(emails)}

    def purchase(self, user_id, quantity, request_key, expected_price_units=None,
                 include_emails=True, platform=None, _locked_price_units=None):
        globals()['request_key'](request_key)
        if type(quantity) is not int or not 1 <= quantity <= self.max_order_quantity:
            raise DomainError('Invalid order quantity')
        if _locked_price_units is not None:
            money(_locked_price_units, True)
        key = f'{user_id}:{request_key}'
        with self.factory.begin() as session:
            user = self._user(session, user_id, True)
            user_platform = user.platform or 'telegram'
            if platform is not None:
                requested_platform = validate_platform(platform)
                if user_platform != requested_platform:
                    raise DomainError('User ID belongs to another platform')
                effective_platform = requested_platform
            else:
                effective_platform = user_platform
            previous = session.scalar(select(Order).where(Order.request_key == key))
            if previous:
                result = (self._order(session, previous) if include_emails else dto(previous))
                return {**result, 'idempotent_replay': True}
            price = int(_locked_price_units) if _locked_price_units is not None else self._price(session, shared_lock=True)
            if expected_price_units is not None and expected_price_units != price:
                raise DomainError('Price changed; please confirm the new price')
            total = quantity * price
            if user.balance_units < total:
                raise DomainError('Insufficient credit')
            inventory = list(session.scalars(select(Email).where(Email.status == 'available').order_by(Email.id)
                                             .limit(quantity).with_for_update(skip_locked=True)))
            if len(inventory) != quantity:
                raise DomainError('Not enough emails available; please try again later')
            order_id = str(uuid4())
            self._ledger(session, user, -total, 'order:' + order_id, 'Email purchase')
            is_direct = effective_platform in ('discord', 'web')
            order = Order(id=order_id, user_id=user_id, platform=effective_platform, quantity=quantity, request_key=key,
                          price_units=price, total_units=total, balance_units=user.balance_units,
                          status='delivered' if is_direct else 'pending',
                          delivered_at=utcnow() if is_direct else None)
            session.add(order)
            session.flush()
            for email in inventory:
                email.status = 'allocated'
                session.add(OrderItem(order_id=order_id, email_id=email.id))
            if is_direct:
                if not self._is_telegram_admin(user):
                    self._enqueue(session, 'discord_order', {
                        'order_id': order_id, 'user_id': user_id, 'user_name': user.name,
                        'platform': effective_platform, 'quantity': quantity, 'total_units': total,
                        'balance_units': user.balance_units, 'status': 'success'},
                        'discord_order:' + order_id)
            else:
                self._enqueue(session, 'telegram_order', {'order_id': order_id, 'user_id': user_id}, 'telegram_order:' + order_id)
            session.flush()
            result = self._order(session, order) if include_emails else dto(order)
            return {**result, 'idempotent_replay': False}

    def list_orders(self, platform='all', limit=500):
        _validate_limit(limit)
        with self.factory() as session:
            statement = select(Order).order_by(Order.created_at.desc())
            if platform in VALID_PLATFORMS:
                statement = statement.where(Order.platform == platform)
            if limit is not None:
                statement = statement.limit(limit)
            return [dto(row) for row in session.scalars(statement)]

    def refund_order(self, actor_id, order_id, reason, request_key):
        actor_id = actor_text(actor_id)
        reason_text(reason)
        globals()['request_key'](request_key)
        with self.factory.begin() as session:
            original = session.get(Order, order_id)
            if original is None:
                raise DomainError('Order not found')
            user = self._user(session, original.user_id, True)
            order = session.scalar(select(Order).where(Order.id == order_id).with_for_update()
                                   .execution_options(populate_existing=True))
            reference = 'refund:' + order_id
            previous = session.scalar(select(Ledger).where(Ledger.reference == reference))
            if previous:
                return {'order_id': order_id, 'status': 'refunded', 'balance_units': previous.after_units}
            if order.status == 'failed':
                raise DomainError('Order has already failed and been refunded')
            already_refunded = int(session.scalar(select(func.coalesce(func.sum(Ledger.delta_units), 0)).where(
                Ledger.reference.like(f'delivery-refund:{order.id}:%'),
                Ledger.delta_units > 0)) or 0)
            remaining = order.total_units - already_refunded
            if remaining <= 0:
                raise DomainError('Order has already been fully refunded')
            self._ledger(session, user, remaining, reference, reason, actor_id)
            order.status = 'refunded'
            if not self._is_telegram_admin(user):
                self._enqueue(session, 'discord_order', {
                    'order_id': order.id, 'user_id': user.id, 'user_name': user.name,
                    'quantity': order.quantity, 'total_units': remaining,
                    'balance_units': user.balance_units, 'status': 'refunded',
                    'failure_reason': reason},
                    'discord_order:refunded:' + order_id)
            deliveries = session.scalars(select(Outbox).where(
                Outbox.topic.in_(['telegram_order', 'telegram_text', 'telegram_document']),
                Outbox.payload['order_id'].as_string() == order_id).with_for_update())
            for delivery in deliveries:
                if delivery.status != 'done':
                    delivery.status = 'done'
                    delivery.lease_token = None
                    delivery.last_error = 'Cancelled: order refunded'
            session.add(Audit(actor_id=actor_id, action='refund_order', details={
                'order_id': order_id, 'reason': reason, 'request_key': request_key,
                'refunded_units': remaining}))
            return {'order_id': order_id, 'status': 'refunded', 'balance_units': user.balance_units}

    def _review_bank_payment(self, session, actor_id, transaction_id, user, reason, request_key):
        bank_payment = session.scalar(select(BankPayment).where(
            BankPayment.trans_ref == transaction_id).with_for_update())
        if bank_payment is None:
            raise DomainError('Payment cannot be credited')
        reference = 'bank-payment:' + transaction_id
        previous = session.scalar(select(Ledger).where(Ledger.reference == reference))
        if previous:
            if previous.user_id != user.id:
                raise DomainError('Payment already belongs to another user')
            return {'status': 'paid', 'user_id': user.id, 'balance_units': previous.after_units}
        if bank_payment.status != 'needs_review':
            raise DomainError('Payment has already been processed')
        topup = session.scalar(select(BankTopup).where(BankTopup.id == bank_payment.topup_id).with_for_update())
        if topup is not None and topup.user_id != user.id:
            raise DomainError('Reserved payment belongs to another user')
        if topup is not None and topup.status == 'paid':
            raise DomainError('This reserved amount has already been credited')
        credit_units = (
            topup.credited_units if topup is not None and bank_payment.amount_satang == topup.expected_satang
            else bank_satang_to_units(bank_payment.amount_satang, self._bank_rate(session, shared_lock=True))
        )
        self._ledger(session, user, credit_units, reference, reason, actor_id)
        bank_payment.status = 'paid'
        if topup is not None:
            topup.status = 'paid'
        payload = {'topup_id': topup.id if topup else transaction_id, 'user_id': user.id,
                   'user_name': user.name, 'platform': user.platform or 'telegram',
                   'amount_units': credit_units, 'balance_units': user.balance_units}
        if (user.platform or 'telegram') == 'telegram':
            self._enqueue(session, 'telegram_topup', payload, 'telegram_bank_review:' + transaction_id)
        self._enqueue(session, 'discord_topup', payload, 'discord_bank_review:' + transaction_id)
        session.add(Audit(actor_id=actor_id, action='review_payment', details={
            'transaction_id': transaction_id, 'user_id': user.id, 'reason': reason,
            'request_key': request_key, 'provider': 'bank'}))
        return {'status': 'paid', 'user_id': user.id, 'balance_units': user.balance_units}

    def review_payment(self, actor_id, transaction_id, user_id, reason, request_key):
        actor_id = actor_text(actor_id)
        reason_text(reason)
        globals()['request_key'](request_key)
        with self.factory.begin() as session:
            user = self._user(session, user_id, True)
            payment = session.scalar(select(Payment).where(Payment.transaction_id == transaction_id).with_for_update())
            if payment is None:
                return self._review_bank_payment(session, actor_id, transaction_id, user, reason, request_key)
            if payment.currency != 'USDT' or payment.amount_units <= 0:
                raise DomainError('Payment cannot be credited')
            reference = 'payment:' + transaction_id
            previous = session.scalar(select(Ledger).where(Ledger.reference == reference))
            if previous:
                if previous.user_id != user_id:
                    raise DomainError('Payment already belongs to another user')
                return {'status': 'paid', 'user_id': user_id, 'balance_units': previous.after_units}
            if payment.status != 'needs_review':
                raise DomainError('Payment has already been processed')
            candidate = session.scalar(select(Topup).where(Topup.expected_units == payment.amount_units))
            if candidate is not None and candidate.user_id != user_id:
                raise DomainError('Reserved payment belongs to another user')
            if candidate is not None:
                candidate = session.scalar(select(Topup).where(Topup.id == candidate.id).with_for_update()
                                           .execution_options(populate_existing=True))
            if candidate is not None and candidate.status == 'paid':
                raise DomainError('This reserved amount has already been credited')
            self._ledger(session, user, payment.amount_units, reference, reason, actor_id)
            payment.status = 'paid'
            if candidate:
                candidate.status = 'paid'
                payment.topup_id = candidate.id
            payload = {'topup_id': candidate.id if candidate else transaction_id, 'user_id': user_id,
                       'user_name': user.name, 'platform': user.platform or 'telegram',
                       'amount_units': payment.amount_units, 'balance_units': user.balance_units}
            if (user.platform or 'telegram') == 'telegram':
                self._enqueue(session, 'telegram_topup', payload, 'telegram_review:' + transaction_id)
            self._enqueue(session, 'discord_topup', payload, 'discord_review:' + transaction_id)
            session.add(Audit(actor_id=actor_id, action='review_payment', details={
                'transaction_id': transaction_id, 'user_id': user_id, 'reason': reason, 'request_key': request_key}))
            return {'status': 'paid', 'user_id': user_id, 'balance_units': user.balance_units}

    def get_order(self, user_id, order_id):
        with self.factory() as session:
            order = session.get(Order, order_id)
            if order is None or order.user_id != user_id:
                raise DomainError('Order not found')
            return self._order(session, order)

    def request_order_resend(self, user_id, order_id, resend_key):
        positive_id(user_id)
        globals()['request_key'](resend_key)
        with self.factory.begin() as session:
            order = session.scalar(select(Order).where(Order.id == order_id).with_for_update())
            if order is None or order.user_id != user_id:
                raise DomainError('Order not found')
            if order.status != 'delivered':
                raise DomainError('ส่งซ้ำได้เฉพาะรายการที่ส่งสำเร็จแล้ว')
            active = session.scalar(select(Outbox.id).where(
                Outbox.topic.in_(('telegram_order', 'telegram_text', 'telegram_document')),
                Outbox.payload['order_id'].as_string() == order_id,
                Outbox.status.in_(('pending', 'processing'))).limit(1))
            if active:
                raise DomainError('รายการส่งซ้ำกำลังดำเนินการอยู่ กรุณารอสักครู่')
            resend_count = int(session.scalar(select(func.count()).select_from(Outbox).where(
                Outbox.topic == 'telegram_order',
                Outbox.dedupe_key.like(f'resend:{order_id}:%'))) or 0)
            if resend_count >= 5:
                raise DomainError('ส่งซ้ำครบจำนวนสูงสุดแล้ว (สูงสุด 5 ครั้งต่อคำสั่งซื้อ)')
            self._enqueue(session, 'telegram_order', {
                'order_id': order.id, 'user_id': user_id,
                'delivery_mode': 'resend', 'refund_eligible': False},
                f'resend:{order_id}:{resend_key}')
            return {'order_id': order.id, 'status': order.status}

    def history(self, user_id, limit=500):
        _validate_limit(limit)
        with self.factory() as session:
            self._user(session, user_id)
            order_q = select(Order).where(Order.user_id == user_id).order_by(Order.created_at.desc())
            ledger_q = select(Ledger).where(Ledger.user_id == user_id).order_by(Ledger.id.desc())
            if limit is not None:
                order_q = order_q.limit(limit)
                ledger_q = ledger_q.limit(limit)
            return {'orders': [dto(row) for row in session.scalars(order_q)],
                    'ledger': [dto(row) for row in session.scalars(ledger_q)],
                    'topups': self._topup_rows(session, user_id, limit=limit)}

    def request_topup(self, user_id, base_units):
        money(base_units, True)
        if base_units % 1_000_000 or base_units > 10000 * UNITS:
            raise DomainError('Topup base must have at most two decimals and be at most 10000 USDT')
        now = utcnow()
        with self.factory.begin() as session:
            self._user(session, user_id, True)
            active = list(session.scalars(select(Topup).where(Topup.user_id == user_id, Topup.status == 'pending').with_for_update()))
            for row in active:
                if aware(row.expires_at) > now:
                    return dto(row)
                row.status = 'expired'
            latest = session.scalar(select(Topup).where(Topup.user_id == user_id)
                                    .order_by(Topup.created_at.desc()).limit(1))
            if latest and (now - aware(latest.created_at)).total_seconds() < self.topup_cooldown_seconds:
                raise DomainError('Please wait 60 seconds before creating another topup request')
            recent_count = session.scalar(select(func.count()).select_from(Topup).where(
                Topup.user_id == user_id, Topup.status != 'paid', Topup.created_at > now - timedelta(hours=24)))
            if recent_count >= self.topup_daily_limit:
                raise DomainError('Topup request limit reached; try again after 24 hours')
            count = 99 if self.precision == 4 else 9
            choices = list(range(1, count + 1))
            while choices:
                suffix = choices.pop(secrets.randbelow(len(choices)))
                expected = base_units + suffix * (10 ** (8 - self.precision))
                topup_id = str(uuid4())
                if insert_once(session, AmountLease, {'amount_units': expected, 'topup_id': topup_id}, 'amount_units'):
                    row = Topup(id=topup_id, user_id=user_id, base_units=base_units, expected_units=expected,
                                status='pending', created_at=now, expires_at=now + timedelta(seconds=self.topup_ttl_seconds))
                    session.add(row)
                    session.flush()
                    return dto(row)
            raise DomainError('No unique payment amounts available; choose another base amount')

    def cancel_topup(self, user_id, topup_id):
        with self.factory.begin() as session:
            self._user(session, user_id, True)
            row = session.scalar(select(Topup).where(Topup.id == topup_id, Topup.user_id == user_id).with_for_update())
            if row is None:
                raise DomainError('Topup not found')
            if row.status == 'pending':
                row.status = 'cancelled'
            return dto(row)

    def list_topups(self, limit=500):
        _validate_limit(limit)
        with self.factory() as session:
            return self._topup_rows(session, limit=limit)

    @staticmethod
    def _topup_rows(session, user_id=None, limit=None):
        bank_query = select(BankTopup).order_by(BankTopup.created_at.desc())
        binance_query = select(Topup).order_by(Topup.created_at.desc())
        gateway_query = select(GatewayTopup).order_by(GatewayTopup.created_at.desc())
        if user_id is not None:
            bank_query = bank_query.where(BankTopup.user_id == user_id)
            binance_query = binance_query.where(Topup.user_id == user_id)
            gateway_query = gateway_query.where(GatewayTopup.user_id == user_id)
        if limit is not None:
            bank_query = bank_query.limit(limit)
            binance_query = binance_query.limit(limit)
            gateway_query = gateway_query.limit(limit)
        rows = []
        for row in session.scalars(binance_query):
            rows.append({'id': row.id, 'user_id': row.user_id, 'provider': 'Binance',
                         'base_units': row.base_units, 'expected_units': row.expected_units,
                         'base_satang': None, 'expected_satang': None, 'credited_units': None,
                         'status': row.status, 'created_at': aware(row.created_at).isoformat(),
                         'expires_at': aware(row.expires_at).isoformat()})
        for row in session.scalars(bank_query):
            rows.append({'id': row.id, 'user_id': row.user_id, 'provider': 'ธนาคาร',
                         'base_units': None, 'expected_units': None,
                         'base_satang': row.base_satang, 'expected_satang': row.expected_satang,
                         'credited_units': row.credited_units, 'status': row.status,
                         'created_at': aware(row.created_at).isoformat(),
                         'expires_at': aware(row.expires_at).isoformat()})
        for row in session.scalars(gateway_query):
            provider = 'Gateway (USDT)' if row.payment_method == 'USDT_BEP20' else 'Gateway (ธนาคาร)'
            rows.append({'id': row.id, 'user_id': row.user_id, 'provider': provider,
                         'platform': row.platform,
                         'base_units': None, 'expected_units': row.amount_units if row.currency == 'USDT' else None,
                         'base_satang': None, 'expected_satang': row.amount_satang,
                         'credited_units': row.credited_units, 'status': row.status,
                         'created_at': aware(row.created_at).isoformat(),
                         'expires_at': aware(row.expires_at).isoformat()})
        ordered = sorted(rows, key=lambda item: item['created_at'], reverse=True)
        return ordered[:limit] if limit is not None else ordered

    def expire_topups(self, now=None):
        now = aware(now or utcnow())
        with self.factory.begin() as session:
            result = session.execute(update(Topup).where(
                Topup.status == 'pending', Topup.expires_at <= now).values(status='expired'))
            return result.rowcount

    def create_bank_topup(self, user_id, base_satang):
        if type(base_satang) is not int or not 15_000 <= base_satang <= 1_000_000:
            raise DomainError('Bank top-up must be at least 150 THB and at most 10000 THB')
        now = utcnow()
        with self.factory.begin() as session:
            self._user(session, user_id, True)
            bank_rate_satang = self._bank_rate(session, shared_lock=True)
            pending = session.scalar(select(BankTopup).where(
                BankTopup.user_id == user_id, BankTopup.status == 'pending').order_by(
                    BankTopup.created_at.desc()).with_for_update())
            if pending and aware(pending.expires_at) > now:
                return dto(pending)
            if pending:
                pending.status = 'failed'
            latest = session.scalar(select(BankTopup).where(BankTopup.user_id == user_id)
                                    .order_by(BankTopup.created_at.desc()).limit(1))
            if latest and (now - aware(latest.created_at)).total_seconds() < self.topup_cooldown_seconds:
                raise DomainError('Please wait before creating another bank top-up request')
            recent = session.scalar(select(func.count()).select_from(BankTopup).where(
                BankTopup.user_id == user_id, BankTopup.created_at > now - timedelta(hours=24)))
            if recent >= self.topup_daily_limit:
                raise DomainError('Bank top-up request limit reached; try again after 24 hours')
            choices = list(range(1, 100))
            while choices:
                suffix = choices.pop(secrets.randbelow(len(choices)))
                expected = base_satang + suffix
                topup_id = str(uuid4())
                if not insert_once(session, BankTopup, {
                    'id': topup_id, 'user_id': user_id, 'base_satang': base_satang,
                    'expected_satang': expected, 'credited_units': bank_satang_to_units(expected, bank_rate_satang),
                    'status': 'pending', 'created_at': now,
                    'expires_at': now + timedelta(minutes=15)}, 'expected_satang'):
                    continue
                row = session.get(BankTopup, topup_id)
                return dto(row)
            raise DomainError('No unique bank transfer amounts available; choose another amount')

    def cancel_bank_topup(self, user_id, topup_id):
        with self.factory.begin() as session:
            self._user(session, user_id, True)
            row = session.scalar(select(BankTopup).where(
                BankTopup.id == topup_id, BankTopup.user_id == user_id).with_for_update())
            if row is None:
                raise DomainError('Bank top-up not found')
            if row.status == 'pending':
                row.status = 'cancelled'
            return dto(row)

    def get_bank_topup(self, user_id, topup_id):
        with self.factory() as session:
            row = session.get(BankTopup, topup_id)
            if row is None or row.user_id != user_id:
                raise DomainError('Bank top-up not found')
            return dto(row)

    def expire_bank_topups(self, now=None):
        now = aware(now or utcnow())
        with self.factory.begin() as session:
            result = session.execute(update(BankTopup).where(
                BankTopup.status == 'pending', BankTopup.expires_at <= now).values(status='failed'))
            return result.rowcount

    def reserve_slip_verification(self, user_id, image_sha256, now=None):
        positive_id(user_id)
        if not isinstance(image_sha256, str) or not re.fullmatch(r'[0-9a-f]{64}', image_sha256):
            raise DomainError('Invalid image hash')
        now = aware(now or utcnow())
        bangkok_date = now.astimezone(ZoneInfo('Asia/Bangkok')).date()
        with self.factory.begin() as session:
            self._user(session, user_id, True)
            duplicate = session.scalar(select(SlipVerificationAttempt).where(
                SlipVerificationAttempt.image_sha256 == image_sha256))
            if duplicate:
                raise DomainError('สลิปรูปนี้เคยส่งตรวจแล้ว ระบบจะไม่ส่งตรวจซ้ำ')
            for slot in range(1, 6):
                try:
                    with session.begin_nested():
                        session.add(SlipVerificationAttempt(
                            user_id=user_id, bangkok_date=bangkok_date, slot=slot,
                            image_sha256=image_sha256, created_at=now))
                        session.flush()
                    return slot
                except IntegrityError:
                    duplicate = session.scalar(select(SlipVerificationAttempt).where(
                        SlipVerificationAttempt.image_sha256 == image_sha256))
                    if duplicate:
                        raise DomainError('สลิปรูปนี้เคยส่งตรวจแล้ว ระบบจะไม่ส่งตรวจซ้ำ') from None
            raise DomainError('ครบโควตาตรวจสลิปแล้ว (สูงสุด 5 ครั้งต่อวันตามเวลาไทย)')

    def release_slip_verification(self, user_id, image_sha256):
        positive_id(user_id)
        if not isinstance(image_sha256, str) or not re.fullmatch(r'[0-9a-f]{64}', image_sha256):
            raise DomainError('Invalid image hash')
        with self.factory.begin() as session:
            self._user(session, user_id, True)
            row = session.scalar(select(SlipVerificationAttempt).where(
                SlipVerificationAttempt.user_id == user_id,
                SlipVerificationAttempt.image_sha256 == image_sha256).with_for_update())
            if row is None:
                return False
            session.delete(row)
            return True

    def complete_bank_topup(self, user_id, topup_id, trans_ref, amount_satang, occurred_at):
        positive_id(user_id)
        if not isinstance(trans_ref, str) or not trans_ref.strip() or len(trans_ref) > 256:
            raise DomainError('Invalid bank transaction reference')
        if type(amount_satang) is not int or amount_satang <= 0:
            raise DomainError('Invalid bank transfer amount')
        if not isinstance(occurred_at, datetime) or occurred_at.tzinfo is None:
            raise DomainError('Bank transaction time must include timezone')
        occurred_at = aware(occurred_at)
        with self.factory.begin() as session:
            user = self._user(session, user_id, True)
            topup = session.scalar(select(BankTopup).where(
                BankTopup.id == topup_id, BankTopup.user_id == user_id).with_for_update())
            if topup is None:
                raise DomainError('Bank top-up not found')
            previous = session.get(BankPayment, trans_ref)
            if previous:
                if previous.topup_id != topup_id:
                    raise DomainError('This transaction reference was already used')
                return {'status': previous.status, 'topup_id': topup_id}
            timely = aware(topup.created_at) <= occurred_at <= aware(topup.expires_at)
            valid = (amount_satang == topup.expected_satang and timely
                     and topup.status in ('pending', 'failed'))
            payment = BankPayment(trans_ref=trans_ref, topup_id=topup_id,
                                  amount_satang=amount_satang, occurred_at=occurred_at,
                                  status='needs_review')
            try:
                with session.begin_nested():
                    session.add(payment)
                    session.flush()
            except IntegrityError:
                raise DomainError('This transaction reference was already used') from None
            if not valid:
                LOG.warning('Bank payment requires manual review: trans_ref=%s topup_id=%s', trans_ref, topup_id)
                return {'status': 'needs_review', 'topup_id': topup_id}
            self._ledger(session, user, topup.credited_units, 'bank-payment:' + trans_ref,
                         'Bank transfer top-up')
            topup.status = payment.status = 'paid'
            payload = {'topup_id': topup.id, 'user_id': user.id, 'user_name': user.name,
                       'platform': user.platform or 'telegram',
                       'amount_units': topup.credited_units, 'balance_units': user.balance_units}
            if (user.platform or 'telegram') == 'telegram':
                self._enqueue(session, 'telegram_topup', payload, 'telegram_bank_topup:' + topup.id)
            self._enqueue(session, 'discord_topup', payload, 'discord_bank_topup:' + topup.id)
            return {'status': 'paid', 'topup_id': topup.id}

    def _validate_gateway_topup_inputs(self, user_id, *, gateway_order_id, order_ref,
                                       credited_units, expires_at, amount_satang,
                                       amount_units, guest_quantity, locked_price_units,
                                       guest_token_hash):
        positive_id(user_id)
        money(credited_units, True)
        if type(amount_units) is not int or not 0 <= amount_units <= MAX_UNITS:
            raise DomainError('Invalid gateway amount')
        if amount_satang is not None and (type(amount_satang) is not int or amount_satang <= 0):
            raise DomainError('Invalid gateway satang amount')
        if guest_quantity is not None and (type(guest_quantity) is not int or not 1 <= guest_quantity <= self.max_order_quantity):
            raise DomainError('Invalid guest quantity')
        if locked_price_units is not None:
            money(locked_price_units, True)
        if guest_token_hash is not None and (not isinstance(guest_token_hash, str) or not re.fullmatch(r'[0-9a-f]{64}', guest_token_hash)):
            raise DomainError('Invalid guest token hash')
        if not isinstance(gateway_order_id, str) or not gateway_order_id.strip() or len(gateway_order_id) > 128:
            raise DomainError('Invalid gateway order ID')
        if not isinstance(order_ref, str) or not order_ref.strip() or len(order_ref) > 128:
            raise DomainError('Invalid gateway order reference')
        if not isinstance(expires_at, datetime) or expires_at.tzinfo is None:
            raise DomainError('Gateway top-up expiry must include timezone')

    def create_gateway_topup(self, user_id, *, gateway_order_id, order_ref, payment_method,
                             currency, credited_units, expires_at, amount_satang=None,
                             amount_units=0, platform=None, guest_quantity=None,
                             locked_price_units=None, guest_token_hash=None):
        self._validate_gateway_topup_inputs(
            user_id, gateway_order_id=gateway_order_id, order_ref=order_ref,
            credited_units=credited_units, expires_at=expires_at, amount_satang=amount_satang,
            amount_units=amount_units, guest_quantity=guest_quantity,
            locked_price_units=locked_price_units, guest_token_hash=guest_token_hash,
        )
        with self.factory.begin() as session:
            user = self._user(session, user_id, True)
            user_platform = user.platform or 'telegram'
            effective_platform = validate_platform(platform) if platform is not None else user_platform
            if user_platform != effective_platform:
                raise DomainError('User ID belongs to another platform')
            existing = session.scalar(select(GatewayTopup).where(
                GatewayTopup.gateway_order_id == gateway_order_id.strip()))
            if existing:
                if existing.user_id != user_id:
                    raise DomainError('Gateway order already belongs to another user')
                return dto(existing)
            row = GatewayTopup(
                id=str(uuid4()), gateway_order_id=gateway_order_id.strip(),
                order_ref=order_ref.strip(), user_id=user_id, platform=effective_platform,
                payment_method=str(payment_method)[:30], currency=str(currency).upper()[:10],
                amount_satang=amount_satang, amount_units=amount_units,
                credited_units=credited_units, guest_quantity=guest_quantity,
                locked_price_units=locked_price_units, guest_token_hash=guest_token_hash,
                status='pending', expires_at=aware(expires_at),
            )
            try:
                with session.begin_nested():
                    session.add(row)
                    session.flush()
            except IntegrityError:
                raise DomainError('Gateway order or reference already exists') from None
            return dto(row)

    def _mark_guest_fulfillment(self, gateway_order_id, status, *, quantity=None):
        with self.factory.begin() as session:
            preview = session.scalar(select(GatewayTopup).where(
                GatewayTopup.gateway_order_id == gateway_order_id))
            if preview is None:
                return
            user = self._user(session, preview.user_id, True)
            row = session.scalar(select(GatewayTopup).where(
                GatewayTopup.id == preview.id).with_for_update()
                .execution_options(populate_existing=True))
            row.fulfillment_status = status
            if status == 'needs_review':
                self._enqueue(session, 'discord_order', {
                    'order_id': row.id, 'user_id': user.id, 'user_name': user.name,
                    'platform': 'web', 'quantity': quantity or row.guest_quantity or 1,
                    'total_units': row.credited_units, 'balance_units': user.balance_units,
                    'status': 'failed',
                    'failure_reason': 'Guest checkout paid but fulfillment failed — manual review required',
                }, 'discord_guest_review:' + gateway_order_id)

    def _auto_fulfill_guest_checkout(self, user_id, platform, order_ref, gateway_order_id,
                                     *, guest_quantity=None, locked_price_units=None):
        if platform != 'web':
            return False
        quantity = guest_quantity
        if quantity is None:
            if not isinstance(order_ref, str):
                return False
            match = re.match(r'^GUEST-(\d+)-[A-F0-9]+$', order_ref.strip())
            if not match:
                return False
            quantity = int(match.group(1))
        try:
            self.purchase(
                user_id, quantity, f'guest:{gateway_order_id}',
                include_emails=False, platform='web',
                _locked_price_units=locked_price_units,
            )
        except DomainError as exc:
            LOG.warning(
                'Guest checkout auto-fulfillment failed for gateway_order_id=%s user_id=%s (%s)',
                gateway_order_id, user_id, type(exc).__name__,
            )
            self._mark_guest_fulfillment(gateway_order_id, 'needs_review', quantity=quantity)
            return True
        self._mark_guest_fulfillment(gateway_order_id, 'fulfilled')
        return True

    def complete_gateway_topup(self, gateway_order_id, *, paid_at=None, order_ref=None):
        if not isinstance(gateway_order_id, str) or not gateway_order_id.strip():
            raise DomainError('Invalid gateway order ID')
        clean_id = gateway_order_id.strip()
        with self.factory.begin() as session:
            preview = session.scalar(select(GatewayTopup).where(
                GatewayTopup.gateway_order_id == clean_id))
            if preview is None:
                raise DomainError('Gateway top-up not found')
            user = self._user(session, preview.user_id, True)
            row = session.scalar(select(GatewayTopup).where(
                GatewayTopup.id == preview.id).with_for_update()
                .execution_options(populate_existing=True))
            if order_ref and isinstance(order_ref, str) and order_ref.strip() != row.order_ref:
                LOG.warning('Gateway order_ref mismatch for gateway_order_id=%s', clean_id)
            reference = 'gateway:' + row.gateway_order_id
            previous = session.scalar(select(Ledger).where(Ledger.reference == reference))
            effective_platform = row.platform or user.platform or 'telegram'
            if previous or row.status == 'paid':
                result = {
                    'status': 'paid', 'topup_id': row.id, 'user_id': row.user_id,
                    'balance_units': previous.after_units if previous else user.balance_units,
                }
            else:
                self._ledger(session, user, row.credited_units, reference, f'Gateway top-up ({row.payment_method})')
                row.status = 'paid'
                row.paid_at = aware(paid_at) if isinstance(paid_at, datetime) else utcnow()
                payload = {'topup_id': row.id, 'user_id': user.id, 'user_name': user.name,
                           'platform': effective_platform,
                           'amount_units': row.credited_units, 'balance_units': user.balance_units}
                if effective_platform == 'telegram':
                    self._enqueue(session, 'telegram_topup', payload, 'telegram_gateway_topup:' + row.id)
                self._enqueue(session, 'discord_topup', payload, 'discord_gateway_topup:' + row.id)
                result = {'status': 'paid', 'topup_id': row.id, 'user_id': user.id, 'balance_units': user.balance_units}
            effective_ref = row.order_ref
            row_user_id = user.id
            guest_quantity = row.guest_quantity
            locked_price_units = row.locked_price_units
        ran_guest = self._auto_fulfill_guest_checkout(
            row_user_id, effective_platform, effective_ref, clean_id,
            guest_quantity=guest_quantity, locked_price_units=locked_price_units,
        )
        if ran_guest:
            result = {**result, 'balance_units': self.get_user(row_user_id)['balance_units']}
        return result

    def expire_gateway_topups(self, now=None, grace_seconds=300):
        if type(grace_seconds) is not int or grace_seconds < 0:
            raise DomainError('Invalid grace period')
        cutoff = aware(now or utcnow()) - timedelta(seconds=grace_seconds)
        with self.factory.begin() as session:
            result = session.execute(update(GatewayTopup).where(
                GatewayTopup.status == 'pending', GatewayTopup.expires_at <= cutoff).values(status='expired'))
            return result.rowcount

    def mark_gateway_topup_status(self, gateway_order_id, status, *, user_id=None):
        if status not in ('expired', 'cancelled', 'failed'):
            raise DomainError('Invalid gateway top-up status')
        if user_id is not None:
            positive_id(user_id)
        with self.factory.begin() as session:
            row = session.scalar(select(GatewayTopup).where(
                GatewayTopup.gateway_order_id == str(gateway_order_id).strip()).with_for_update())
            if row is None or (user_id is not None and row.user_id != user_id):
                raise DomainError('ไม่พบรายการเติมเครดิตนี้' if user_id is not None else 'Gateway top-up not found')
            if row.status == 'pending':
                row.status = status
            return dto(row)

    def get_user_gateway_topup(self, user_id, gateway_order_id):
        positive_id(user_id)
        if not isinstance(gateway_order_id, str) or not gateway_order_id.strip():
            raise DomainError('ไม่พบรายการเติมเครดิตนี้')
        with self.factory() as session:
            row = session.scalar(select(GatewayTopup).where(
                GatewayTopup.gateway_order_id == gateway_order_id.strip()))
            if row is None or row.user_id != user_id:
                raise DomainError('ไม่พบรายการเติมเครดิตนี้')
            return dto(row)

    def list_pending_gateway_topups(self, limit=100):
        _validate_limit(limit)
        with self.factory() as session:
            query = select(GatewayTopup).where(GatewayTopup.status == 'pending').order_by(GatewayTopup.created_at)
            if limit is not None:
                query = query.limit(limit)
            return [dto(row) for row in session.scalars(query)]

    def get_gateway_topup(self, gateway_order_id):
        if not isinstance(gateway_order_id, str) or not gateway_order_id.strip():
            raise DomainError('Invalid gateway order ID')
        with self.factory() as session:
            row = session.scalar(select(GatewayTopup).where(GatewayTopup.gateway_order_id == gateway_order_id.strip()))
            if row is None:
                raise DomainError('Gateway top-up not found')
            return dto(row)

    def list_payments(self, limit=500):
        _validate_limit(limit)
        with self.factory() as session:
            bank_rate = self._read_bank_rate(session)
            pay_q = select(Payment).order_by(Payment.occurred_at.desc())
            bank_q = (select(BankPayment, BankTopup)
                      .join(BankTopup, BankPayment.topup_id == BankTopup.id)
                      .order_by(BankPayment.occurred_at.desc()))
            if limit is not None:
                pay_q = pay_q.limit(limit)
                bank_q = bank_q.limit(limit)
            rows = [dto(row) for row in session.scalars(pay_q)]
            for bp, bt in session.execute(bank_q).all():
                amt_units = (bt.credited_units if bp.amount_satang == bt.expected_satang
                             else bank_satang_to_units(bp.amount_satang, bank_rate))
                rows.append({
                    'transaction_id': bp.trans_ref,
                    'amount_units': amt_units,
                    'currency': 'THB',
                    'receiver_id': f'{bp.amount_satang / 100:.2f} THB',
                    'order_type': 'BANK_TRANSFER',
                    'occurred_at': aware(bp.occurred_at).isoformat(),
                    'status': bp.status,
                    'topup_id': bp.topup_id,
                })
            ordered = sorted(rows, key=lambda item: item['occurred_at'], reverse=True)
            return ordered[:limit] if limit is not None else ordered

    def _finalize_order_delivery(self, session, order_id):
        order = session.scalar(select(Order).where(Order.id == order_id).with_for_update())
        if order is None or order.status in ('refunded', 'delivered', 'failed', 'partial_failed'):
            return
        rows = list(session.scalars(select(Outbox).where(
            Outbox.topic.in_(['telegram_order', 'telegram_text', 'telegram_document']),
            Outbox.payload['order_id'].as_string() == order_id)))
        parents = [row for row in rows if row.topic == 'telegram_order']
        email_parts = [row for row in rows if row.topic == 'telegram_text'
                       and row.payload.get('delivery_kind') != 'summary'
                       and row.payload.get('refund_eligible') is True]
        if (not parents or any(row.status != 'done' for row in parents) or not email_parts
                or any(row.status not in ('done', 'failed') for row in email_parts)):
            return
        failed_parts = [row for row in email_parts if row.status == 'failed']
        if not failed_parts:
            order.status = 'delivered'
            order.delivered_at = utcnow()
            user = session.get(User, order.user_id)
            if not self._is_telegram_admin(user):
                self._enqueue(session, 'discord_order', {
                    'order_id': order.id, 'user_id': user.id, 'user_name': user.name,
                    'quantity': order.quantity, 'total_units': order.total_units,
                    'balance_units': order.balance_units, 'status': 'success'},
                    'discord_order:' + order.id)
            return

        failed_count = sum(row.payload['email_count'] for row in failed_parts
                           if type(row.payload.get('email_count')) is int
                           and row.payload['email_count'] > 0)
        if not 0 < failed_count <= order.quantity:
            return
        refund_rows = []
        for row in failed_parts:
            reference = f'delivery-refund:{order.id}:{row.id}'
            ledger = session.scalar(select(Ledger).where(Ledger.reference == reference))
            if ledger and ledger.delta_units > 0:
                refund_rows.append((row, ledger))
        refunded_count = sum(row.payload['email_count'] for row, _ in refund_rows)
        refund_units = sum(ledger.delta_units for _, ledger in refund_rows)
        review_required = refunded_count != failed_count
        order.status = ('delivery_review' if review_required else
                        'failed' if failed_count == order.quantity else 'partial_failed')
        if order.status == 'partial_failed' or (order.status == 'delivery_review' and failed_count < order.quantity):
            order.delivered_at = utcnow()
        user = session.get(User, order.user_id)
        self._enqueue(session, 'telegram_delivery_failure', {
            'order_id': order.id, 'user_id': user.id, 'failed_emails': failed_count,
            'refund_units': refund_units, 'refund_applied': bool(refund_units),
            'review_required': review_required,
            'balance_units': user.balance_units},
            'telegram_delivery_failure:' + order.id)
        if not self._is_telegram_admin(user):
            self._enqueue(session, 'discord_order', {
                'order_id': order.id, 'user_id': user.id, 'user_name': user.name,
                'quantity': failed_count, 'total_units': refund_units,
                'balance_units': user.balance_units, 'status': 'failed',
                'failure_reason': 'Telegram rejected email delivery'},
                'discord_order:delivery-failed:' + order.id)

    @staticmethod
    def _email_failure_refund_eligible(session, row, order):
        eligibility = row.payload.get('refund_eligible')
        if type(eligibility) is bool:
            return eligibility
        match = re.match(r'^delivery:(\d+):text:\d+$', row.dedupe_key)
        if not match:
            return False
        parent = session.get(Outbox, int(match.group(1)))
        return bool(parent and parent.topic == 'telegram_order'
                    and parent.payload.get('order_id') == order.id
                    and parent.dedupe_key == 'telegram_order:' + order.id)

    def mark_order_delivered(self, order_id):
        with self.factory.begin() as session:
            self._finalize_order_delivery(session, order_id)

    def record_payment(self, transaction_id, amount_units, currency, occurred_at, receiver_id='', order_type='C2C'):
        if not isinstance(transaction_id, str) or not transaction_id or len(transaction_id) > 256:
            raise DomainError('Invalid payment transaction ID')
        money(amount_units)
        if not isinstance(occurred_at, datetime) or occurred_at.tzinfo is None:
            raise DomainError('Payment time must include timezone')
        if not isinstance(currency, str) or len(currency) > 20 or len(receiver_id) > 160 or len(order_type) > 30:
            raise DomainError('Invalid payment metadata')
        currency, occurred_at = currency.upper(), aware(occurred_at)
        with self.factory.begin() as session:
            candidate = session.scalar(select(Topup).where(Topup.expected_units == amount_units)) if currency == 'USDT' and amount_units > 0 else None
            user = self._user(session, candidate.user_id, True) if candidate else None
            if candidate:
                candidate = session.scalar(select(Topup).where(Topup.id == candidate.id).with_for_update()
                                           .execution_options(populate_existing=True))
            inserted = insert_once(session, Payment, {'transaction_id': transaction_id, 'amount_units': amount_units,
                        'currency': currency, 'receiver_id': receiver_id, 'order_type': order_type,
                        'occurred_at': occurred_at, 'status': 'needs_review'}, 'transaction_id')
            payment = session.get(Payment, transaction_id)
            if not inserted:
                return {'status': payment.status, 'topup_id': payment.topup_id}
            if (candidate and candidate.status in ('pending', 'expired')
                    and aware(candidate.created_at) <= occurred_at <= aware(candidate.expires_at)):
                self._ledger(session, user, amount_units, 'payment:' + transaction_id, 'USDT topup')
                candidate.status = 'paid'
                payment.status, payment.topup_id = 'paid', candidate.id
                payload = {'topup_id': candidate.id, 'user_id': user.id, 'user_name': user.name,
                           'platform': user.platform or 'telegram',
                           'amount_units': amount_units,
                           'balance_units': user.balance_units}
                if (user.platform or 'telegram') == 'telegram':
                    self._enqueue(session, 'telegram_topup', payload, 'telegram_topup:' + candidate.id)
                self._enqueue(session, 'discord_topup', payload, 'discord_topup:' + candidate.id)
            else:
                LOG.warning('Binance payment requires manual review: transaction_id=%s currency=%s', transaction_id, currency)
            return {'status': payment.status, 'topup_id': payment.topup_id}

    def get_checkpoint(self, name):
        with self.factory() as session:
            row = session.get(Checkpoint, name)
            return aware(row.value) if row else None

    def set_checkpoint(self, name, value):
        if not isinstance(value, datetime) or value.tzinfo is None:
            raise DomainError('Checkpoint must include timezone')
        with self.factory.begin() as session:
            insert_once(session, Checkpoint, {'name': name, 'value': value}, 'name')
            row = session.scalar(select(Checkpoint).where(Checkpoint.name == name).with_for_update())
            if aware(value) > aware(row.value):
                row.value = value

    def _enqueue(self, session, topic, payload, dedupe_key):
        insert_once(session, Outbox, {'topic': topic, 'payload': dict(payload), 'dedupe_key': dedupe_key,
                    'status': 'pending', 'attempts': 0, 'available_at': utcnow(), 'last_error': ''}, 'dedupe_key')

    def enqueue(self, topic, payload, dedupe_key):
        if not isinstance(topic, str) or len(topic) > 60 or not isinstance(dedupe_key, str) or len(dedupe_key) > 300:
            raise DomainError('Invalid notification metadata')
        with self.factory.begin() as session:
            self._enqueue(session, topic, payload, dedupe_key)

    def claim_outbox(self, limit=20):
        now = utcnow()
        with self.factory.begin() as session:
            session.execute(update(Outbox).where(
                Outbox.topic == 'discord_order',
                Outbox.payload['status'].as_string() == 'pending',
                Outbox.status != 'done').values(
                    status='done', lease_token=None,
                    last_error='Superseded by final order status notification'))
            priority = case((Outbox.topic.in_(('discord_order', 'discord_topup')), 1), else_=0)
            rows = list(session.scalars(select(Outbox).where(
                        Outbox.status.in_(('pending', 'processing')), Outbox.available_at <= now)
                        .order_by(priority, Outbox.available_at, Outbox.id)
                        .limit(limit).with_for_update(skip_locked=True)))
            for row in rows:
                row.status = 'processing'
                row.attempts += 1
                row.available_at = now + timedelta(seconds=self.outbox_lease_seconds)
                row.lease_token = str(uuid4())
            return [dto(row) for row in rows]

    def _maybe_auto_refund_delivery(self, session, row):
        order = session.scalar(select(Order).where(
            Order.id == row.payload.get('order_id')).with_for_update())
        email_count = row.payload.get('email_count')
        if (order is None or row.payload.get('user_id') != order.user_id
                or type(email_count) is not int or not 0 < email_count <= order.quantity):
            return
        if self._email_failure_refund_eligible(session, row, order):
            if order.status == 'refunded':
                return
            doc_delivered = session.scalar(select(Outbox.id).where(
                Outbox.topic == 'telegram_document',
                Outbox.payload['order_id'].as_string() == order.id,
                Outbox.status == 'done').limit(1)) is not None
            if doc_delivered:
                return
            reference = f'delivery-refund:{order.id}:{row.id}'
            if session.scalar(select(Ledger).where(Ledger.reference == reference)) is not None:
                return
            already_refunded = int(session.scalar(select(func.coalesce(func.sum(Ledger.delta_units), 0)).where(
                Ledger.reference.like(f'delivery-refund:{order.id}:%'),
                Ledger.delta_units > 0)) or 0)
            refund_amount = min(email_count * order.price_units, max(0, order.total_units - already_refunded))
            if refund_amount > 0:
                user = self._user(session, order.user_id, True)
                self._ledger(session, user, refund_amount, reference,
                             'Automatic refund for undelivered email', 'system:delivery')
        else:
            user = self._user(session, order.user_id, True)
            self._enqueue(session, 'telegram_delivery_failure', {
                'order_id': order.id, 'user_id': user.id,
                'failed_emails': email_count, 'refund_units': 0,
                'refund_applied': False, 'review_required': order.status != 'delivered',
                'balance_units': user.balance_units},
                f'telegram_delivery_failure:{order.id}:part:{row.id}')

    def _apply_delivery_kind_payload(self, session, row, delivery_kind, email_count, refund_eligible):
        if row.topic != 'telegram_text':
            raise DomainError('Invalid delivery part type')
        row.payload = {**row.payload, 'delivery_kind': delivery_kind}
        if delivery_kind == 'email':
            eligible = refund_eligible
            if eligible is None:
                order_for_email = session.get(Order, row.payload.get('order_id'))
                eligible = bool(order_for_email and self._email_failure_refund_eligible(
                    session, row, order_for_email))
            row.payload = {**row.payload, 'email_count': email_count, 'refund_eligible': eligible}

    def finish_outbox(self, id, success, error='', retry_seconds=30, lease_token=None,
                      permanent_failure=False, delivery_kind='', email_count=None,
                      refund_eligible=None):
        if (type(permanent_failure) is not bool or (success and permanent_failure)
                or delivery_kind not in ('', 'email', 'summary')
                or (refund_eligible is not None and type(refund_eligible) is not bool)
                or (delivery_kind == 'email'
                    and (type(email_count) is not int or not 1 <= email_count <= 10000))
                or (delivery_kind != 'email' and email_count is not None)):
            raise DomainError('Invalid delivery failure state')
        with self.factory.begin() as session:
            initial = session.get(Outbox, id)
            if initial is None:
                raise DomainError('Notification not found')
            if initial.topic in ('telegram_order', 'telegram_text', 'telegram_document'):
                original = session.get(Order, initial.payload.get('order_id'))
                if original is not None:
                    self._user(session, original.user_id, True)
                    session.scalar(select(Order).where(Order.id == original.id).with_for_update())
            row = session.scalar(select(Outbox).where(Outbox.id == id).with_for_update()
                                 .execution_options(populate_existing=True))
            if row is None:
                raise DomainError('Notification not found')
            if (row.status != 'processing' or not lease_token or row.lease_token != lease_token
                    or aware(row.available_at) <= utcnow()):
                return False
            if delivery_kind:
                self._apply_delivery_kind_payload(session, row, delivery_kind, email_count, refund_eligible)
            row.status = 'done' if success else ('failed' if permanent_failure else 'pending')
            row.lease_token = None
            row.last_error = '' if success else (
                'Delivery permanently rejected' if permanent_failure else 'Delivery failed; retry scheduled')
            row.available_at = utcnow() + timedelta(seconds=max(0, min(retry_seconds, 86400)))
            if permanent_failure and row.topic == 'telegram_text' and row.payload.get('delivery_kind') == 'email':
                self._maybe_auto_refund_delivery(session, row)
            if row.topic in ('telegram_order', 'telegram_text', 'telegram_document'):
                session.flush()
                self._finalize_order_delivery(session, row.payload.get('order_id'))
            return True
