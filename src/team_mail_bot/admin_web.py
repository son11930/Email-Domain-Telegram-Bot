"""Server-rendered administration with private, short-lived server sessions."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import http.cookiejar
import ipaddress
import json
import logging
import re
import secrets
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_UP, Decimal, InvalidOperation
from pathlib import Path
from threading import Lock
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import ClientDisconnect

from .core import UNITS as CORE_UNITS
from .core import DomainError, bank_satang_to_units
from .payment_gateway import PaymentGatewayClient, PaymentGatewayError

UNITS = 100_000_000
THAI_TIME = ZoneInfo('Asia/Bangkok')
LOG = logging.getLogger(__name__)


_GATEWAY_ORDER_ALLOWLIST = (
    'id', 'order_ref', 'status', 'paid_at', 'expires_at',
    'uniqueAmountBaht', 'baseAmountBaht', 'uniqueAmountUsdt',
    'walletAddress', 'qrDataUrl', 'paymentMethod', 'currency',
)
_CSP_HEADER = (
    "default-src 'self'; script-src 'self'; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
    "font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; "
    "object-src 'none'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
)
_AUTH_VERIFY_TTL_SECONDS = 90.0


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else 'unknown'


def _strict_json_int(raw: object, name: str) -> int:
    if type(raw) is not int:
        raise HTTPException(400, f'Invalid {name}')
    return raw


def _is_platform_conflict(exc: DomainError) -> bool:
    return 'another platform' in str(exc).lower()


def _parse_json_object(raw: bytes) -> dict:
    try:
        body = json.loads(raw.decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(400, 'Invalid JSON payload') from None
    if not isinstance(body, dict):
        raise HTTPException(400, 'Invalid JSON object')
    return body


def _extract_customer_ip(request: Request, body: dict) -> str | None:
    body_ip = body.get('customer_ip')
    if body_ip is not None and not isinstance(body_ip, str):
        raise HTTPException(400, 'Invalid customer_ip')
    raw = (body_ip.strip() if isinstance(body_ip, str) and body_ip.strip()
           else (request.headers.get('X-Customer-IP') or '').strip())
    if not raw:
        return None
    if len(raw) > 64:
        raise HTTPException(400, 'Invalid customer_ip')
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        raise HTTPException(400, 'Invalid customer_ip') from None


def _gateway_http_status(exc: PaymentGatewayError) -> int:
    return exc.status_code if exc.status_code in (400, 409) else 502


def _parse_store_whole_baht(raw: object) -> int:
    if isinstance(raw, bool):
        raise HTTPException(400, 'amount_baht must be a whole integer between 1 and 100000')
    try:
        dec = Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        raise HTTPException(400, 'amount_baht must be a whole integer between 1 and 100000') from None
    if not dec.is_finite() or not 1 <= dec <= 100_000 or dec != dec.to_integral_value():
        raise HTTPException(400, 'amount_baht must be a whole integer between 1 and 100000')
    return int(dec)


def _parse_store_usdt(raw: object) -> Decimal:
    if raw is None or isinstance(raw, bool):
        raise HTTPException(400, 'amount_usdt must be between 1 and 10000')
    try:
        dec = Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        raise HTTPException(400, 'amount_usdt must be between 1 and 10000') from None
    scaled = dec * Decimal(10_000)
    if not dec.is_finite() or not Decimal(1) <= dec <= Decimal(10_000) or scaled != scaled.to_integral_value():
        raise HTTPException(400, 'amount_usdt must be between 1 and 10000 with at most 4 decimals')
    return dec


def _allowlisted_gateway_order(gw_order: object) -> dict:
    if not isinstance(gw_order, dict):
        return {}
    return {k: gw_order[k] for k in _GATEWAY_ORDER_ALLOWLIST if k in gw_order}


def _verify_webhook_auth(request: Request, raw_body: bytes, expected_secret: str) -> None:
    if not expected_secret:
        raise HTTPException(401, 'Invalid webhook secret')
    provided_sig = (request.headers.get('X-Webhook-Signature') or '').strip()
    if provided_sig:
        ts_raw = (request.headers.get('X-Webhook-Timestamp') or '').strip()
        try:
            ts_val = int(ts_raw)
        except ValueError:
            raise HTTPException(401, 'Invalid webhook timestamp') from None
        if abs(time.time() - ts_val) > 300:
            raise HTTPException(401, 'Expired webhook timestamp')
        try:
            body_text = raw_body.decode('utf-8')
        except UnicodeDecodeError:
            raise HTTPException(400, 'Invalid JSON payload') from None
        msg = f'{ts_raw}.{body_text}'.encode()
        expected_sig = hmac.new(expected_secret.encode(), msg, hashlib.sha256).hexdigest()
        cleaned = provided_sig[7:] if provided_sig.lower().startswith('sha256=') else provided_sig
        if not secrets.compare_digest(cleaned.lower(), expected_sig):
            raise HTTPException(401, 'Invalid webhook signature')
        return
    provided_secret = request.headers.get('X-Webhook-Secret', '')
    if not secrets.compare_digest(provided_secret, expected_secret):
        raise HTTPException(401, 'Invalid webhook secret')


def _guest_quantity_from_topup(topup: dict) -> int:
    qty = topup.get('guest_quantity')
    if type(qty) is int and qty > 0:
        return qty
    match = re.match(r'^GUEST-(\d+)-[A-F0-9]+$', str(topup.get('order_ref', '')))
    if not match:
        raise HTTPException(400, 'Not a guest checkout order')
    return int(match.group(1))


def _verify_guest_token(request: Request, topup: dict) -> None:
    expected_hash = topup.get('guest_token_hash')
    provided = request.headers.get('X-Guest-Token')
    if provided is None:
        provided = request.query_params.get('guest_token')
    if expected_hash and provided is not None:
        digest = hashlib.sha256(str(provided).encode('utf-8')).hexdigest()
        if not secrets.compare_digest(digest, str(expected_hash)):
            raise HTTPException(403, 'Invalid guest token')


def _paid_needs_review_response(quantity: int) -> JSONResponse:
    return JSONResponse({
        'ok': False,
        'status': 'PAID_NEEDS_REVIEW',
        'quantity': quantity,
        'error': 'Order paid but requires manual stock review',
    }, status_code=409)


def _apply_security_headers(response, public_base_url: str, *, cache_static: bool = False):
    cache_control = (
        'public, max-age=3600'
        if cache_static and 200 <= getattr(response, 'status_code', 500) < 400
        else 'no-store'
    )
    headers = {
        'Cache-Control': cache_control,
        'X-Content-Type-Options': 'nosniff',
        'Referrer-Policy': 'no-referrer',
        'X-Frame-Options': 'DENY',
        'Content-Security-Policy': _CSP_HEADER,
    }
    if str(public_base_url or '').startswith('https://'):
        headers['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains'
    response.headers.update(headers)
    return response


def _error_text_or_json(request: Request, message: str, status_code: int):
    if request.url.path.startswith(('/api/', '/webhooks/')):
        return JSONResponse({'ok': False, 'error': message}, status_code=status_code)
    return PlainTextResponse(message, status_code=status_code)


def _payload_too_large(request: Request):
    if request.url.path.startswith(('/api/', '/webhooks/')):
        return JSONResponse({'ok': False, 'error': 'Payload too large'}, status_code=413)
    return PlainTextResponse('ไฟล์ใหญ่เกินกำหนด', status_code=413)


def _build_inventory_chart(avail: int, alloc: int, deleted: int) -> dict | None:
    inv_total = avail + alloc + deleted
    if inv_total <= 0:
        return None
    circ = 263.89
    seg_avail = round(avail / inv_total * circ, 2)
    seg_alloc = round(alloc / inv_total * circ, 2)
    seg_del = round(deleted / inv_total * circ, 2)
    return {
        'available': avail, 'allocated': alloc, 'deleted': deleted, 'total': inv_total,
        'seg_avail': seg_avail, 'seg_alloc': seg_alloc, 'seg_del': seg_del,
        'off_alloc': round(-seg_avail, 2), 'off_del': round(-(seg_avail + seg_alloc), 2),
    }


def _build_credit_flow_chart(summary: dict, bank_cnt: int, binance_cnt: int) -> dict | None:
    if not isinstance(summary, dict) or not ('total_topup_units' in summary or 'total_sales_units' in summary):
        return None
    topup_u = int(summary.get('total_topup_units', 0) or 0)
    sales_u = int(summary.get('total_sales_units', 0) or 0)
    max_u = max(topup_u, sales_u, 1)
    prov_max = max(bank_cnt, binance_cnt, 1)
    return {
        'topup_units': topup_u, 'sales_units': sales_u,
        'topup_pct': round(topup_u / max_u * 100) if topup_u else 0,
        'sales_pct': round(sales_u / max_u * 100) if sales_u else 0,
        'bank_count': bank_cnt, 'binance_count': binance_cnt,
        'bank_pct': round(bank_cnt / prov_max * 100) if bank_cnt else 0,
        'binance_pct': round(binance_cnt / prov_max * 100) if binance_cnt else 0,
    }


def _build_dashboard_from_feeds(summary: dict, feeds: dict):
    charts = {}
    inv = feeds.get('inventory', {})
    if isinstance(summary, dict) and 'users' in summary:
        inv_chart = _build_inventory_chart(
            int(inv.get('available', 0)), int(inv.get('allocated', 0)), int(inv.get('deleted', 0)))
        if inv_chart:
            charts['inventory'] = inv_chart
    prov = feeds.get('provider_counts', {})
    credit_flow = _build_credit_flow_chart(
        summary, int(prov.get('bank_count', 0)), int(prov.get('binance_count', 0)))
    if credit_flow:
        charts['credit_flow'] = credit_flow
    daily = feeds.get('daily_orders', [])
    if daily and (feeds.get('recent_orders') or any(int(d.get('qty', 0)) for d in daily)):
        max_qty = max((int(d.get('qty', 0)) for d in daily), default=0) or 1
        charts['daily_orders'] = [
            {'label': d['label'], 'qty': int(d['qty']),
             'pct': max(4, round(int(d['qty']) / max_qty * 100)) if int(d['qty']) else 4}
            for d in daily
        ]
    return feeds.get('recent_orders', [])[:5], feeds.get('recent_topups', [])[:5], charts


def _build_dashboard_legacy(service, summary: dict):
    orders_list, topups_list = [], []
    try:
        raw_orders = service.list_orders()
        if isinstance(raw_orders, list):
            orders_list = [row for row in raw_orders if isinstance(row, dict) and 'quantity' in row]
    except Exception:  # noqa: BLE001 - optional dashboard feed
        orders_list = []
    try:
        raw_topups = service.list_topups()
        if isinstance(raw_topups, list):
            topups_list = [row for row in raw_topups if isinstance(row, dict) and 'provider' in row]
    except Exception:  # noqa: BLE001 - optional dashboard feed
        topups_list = []
    charts = {}
    try:
        if isinstance(summary, dict) and 'users' in summary:
            inv_chart = _build_inventory_chart(
                len(service.list_emails(status='available')),
                len(service.list_emails(status='allocated')),
                len(service.list_emails(status='deleted')))
            if inv_chart:
                charts['inventory'] = inv_chart
    except Exception:  # noqa: BLE001 - optional chart data
        charts.pop('inventory', None)
    bank_cnt = sum(1 for t in topups_list if t.get('provider') in ('ธนาคาร', 'Gateway (ธนาคาร)'))
    binance_cnt = sum(1 for t in topups_list if t.get('provider') in ('Binance', 'Gateway (USDT)'))
    credit_flow = _build_credit_flow_chart(summary, bank_cnt, binance_cnt)
    if credit_flow:
        charts['credit_flow'] = credit_flow
    if orders_list:
        today_th = datetime.now(THAI_TIME).date()
        day_buckets = {today_th - timedelta(days=i): 0 for i in range(6, -1, -1)}
        for order in orders_list:
            if order.get('status') == 'refunded' or not order.get('created_at'):
                continue
            try:
                dt = datetime.fromisoformat(str(order['created_at']))
                dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt
                d_th = dt.astimezone(THAI_TIME).date()
                if d_th in day_buckets:
                    day_buckets[d_th] += int(order.get('quantity', 0) or 0)
            except (ValueError, TypeError, OverflowError):
                continue
        max_qty = max(day_buckets.values(), default=0) or 1
        charts['daily_orders'] = [
            {'label': d.strftime('%d/%m'), 'qty': q, 'pct': max(4, round(q / max_qty * 100)) if q else 4}
            for d, q in day_buckets.items()
        ]
    return orders_list[:5], topups_list[:5], charts


def _parse_iso_utc(raw: object, fallback_minutes: int | None = None) -> datetime | None:
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = datetime.fromisoformat(raw.strip())
            return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
        except ValueError:
            pass
    if fallback_minutes is None:
        return None
    return datetime.now(UTC) + timedelta(minutes=fallback_minutes)


def thai_datetime(value):
    if not value:
        return '—'
    try:
        parsed = datetime.fromisoformat(str(value))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(THAI_TIME).strftime('%d/%m/%Y %H:%M:%S') + ' น. (เวลาไทย)'
    except (TypeError, ValueError, OverflowError):
        return str(value)


def audit_action(value):
    return {
        'import_emails': 'เพิ่มอีเมล', 'delete_email': 'ลบอีเมล',
        'delete_emails': 'ลบอีเมลหลายรายการ', 'adjust_credit': 'ปรับเครดิต',
        'set_price': 'เปลี่ยนราคา', 'set_bank_rate': 'เปลี่ยนอัตราเติมเงินธนาคาร',
        'refund_order': 'คืนเครดิตคำสั่งซื้อ',
        'review_payment': 'ตรวจสอบและยืนยันเงินเข้า',
    }.get(value, str(value))


def audit_details(value):
    if not isinstance(value, dict):
        return str(value)
    pieces = []
    if 'user_id' in value:
        pieces.append('Telegram ID ' + str(value['user_id']))
    if 'delta_units' in value:
        delta = Decimal(value['delta_units']) / UNITS
        pieces.append('ปรับเครดิต ' + ('+' if delta > 0 else '') + format(delta, 'f') + ' credit')
    elif 'price_units' in value:
        pieces.append('ราคาใหม่ ' + format(Decimal(value['price_units']) / UNITS, 'f') + ' credit/เมล')
    elif 'bank_rate_satang' in value:
        pieces.append('อัตราใหม่ ' + format(Decimal(value['bank_rate_satang']) / 100, '.2f') + ' บาท/credit')
    elif 'added' in value:
        pieces.append('เพิ่ม ' + str(value['added']) + ' เมล · ซ้ำ ' + str(value.get('duplicate', 0))
                      + ' · ไม่ผ่าน ' + str(value.get('invalid', 0)))
    if 'before_units' in value:
        pieces.append('ราคาเดิม ' + format(Decimal(value['before_units']) / UNITS, 'f') + ' credit/เมล')
    if 'before_satang' in value:
        pieces.append('อัตราเดิม ' + format(Decimal(value['before_satang']) / 100, '.2f') + ' บาท/credit')
    if 'email_id' in value:
        pieces.append('รหัสอีเมล ' + str(value['email_id']))
    if 'email_ids' in value:
        pieces.append('รหัสอีเมล ' + ', '.join(str(item) for item in value['email_ids']))
    if 'deleted' in value:
        pieces.append('ลบสำเร็จ ' + str(value['deleted']) + ' รายการ')
    for key, label in (('order_id', 'คำสั่งซื้อ'), ('transaction_id', 'ธุรกรรม')):
        if key in value:
            pieces.append(label + ' ' + str(value[key]))
    if value.get('reason'):
        pieces.append('เหตุผล: ' + str(value['reason']))
    return ' · '.join(pieces) if pieces else ' · '.join(str(k) + ': ' + str(v) for k, v in value.items())


def web_status(value):
    return {
        'pending': 'รอโอน', 'expired': 'หมดเวลา', 'cancelled': 'ยกเลิก',
        'paid': 'สำเร็จ', 'needs_review': 'รอตรวจสอบ', 'delivered': 'ส่งแล้ว',
        'refunded': 'คืนเครดิตแล้ว', 'failed': 'ส่งไม่สำเร็จ (คืนเครดิตแล้ว)',
        'partial_failed': 'ส่งบางส่วน (คืนเครดิตเฉพาะเมลที่ส่งไม่ได้)', 'available': 'พร้อมขาย',
        'delivery_review': 'ส่งไม่สำเร็จ (รอตรวจเครดิต)',
        'allocated': 'ขายแล้ว', 'deleted': 'ลบแล้ว', 'processing': 'กำลังดำเนินการ',
    }.get(value, str(value))


class _NoCookieJar(http.cookiejar.CookieJar):
    def extract_cookies(self, response, request):
        return None


class SupabaseAuth:
    def __init__(self, settings):
        self.url = settings.supabase_url.rstrip('/')
        self.key = settings.supabase_publishable_key
        self._client = httpx.Client(timeout=15, cookies=_NoCookieJar())

    def close(self):
        self._client.close()

    def login(self, email, password):
        response = self._client.post(
            self.url + '/auth/v1/token?grant_type=password',
            headers={'apikey': self.key}, json={'email': email, 'password': password})
        response.raise_for_status()
        data = response.json()
        return data['access_token'], data['user']['id']

    def verify(self, token):
        response = self._client.get(self.url + '/auth/v1/user', headers={
            'apikey': self.key, 'Authorization': 'Bearer ' + token})
        response.raise_for_status()
        return response.json()['id']


@dataclass(frozen=True)
class Session:
    csrf: str
    expires: float
    token: str = ''
    subject: str = ''
    verified_until: float = 0.0


def amount(value):
    try:
        number = Decimal(str(value))
        scaled = number * UNITS
        if not number.is_finite() or scaled != scaled.to_integral_value() or abs(number) > 1_000_000:
            raise ValueError()
        return int(scaled)
    except (InvalidOperation, ValueError, OverflowError):
        raise HTTPException(400, 'จำนวนเครดิตไม่ถูกต้อง') from None


def bank_rate_satang(value):
    try:
        number = Decimal(str(value))
        scaled = number * 100
        if (not number.is_finite() or number <= 0 or scaled != scaled.to_integral_value()
                or scaled > 1_000_000_000):
            raise ValueError()
        return int(scaled)
    except (InvalidOperation, ValueError, OverflowError):
        raise ValueError() from None


def management_signature(secret, actor, payload):
    fields = ('action', 'reason', 'key', 'price', 'bank_rate', 'order_id', 'transaction_id', 'user_id')
    message = json.dumps([actor, *(str(payload.get(field, '')) for field in fields)],
                         ensure_ascii=False, separators=(',', ':')).encode()
    return hmac.new(str(secret).encode(), message, hashlib.sha256).hexdigest()


def management_fields(values):
    limits = {'price': 120, 'bank_rate': 32, 'order_id': 120,
              'transaction_id': 256, 'user_id': 120}
    fields = {name: str(values.get(name, '')) for name in limits}
    if any(len(value) > limits[name] for name, value in fields.items()):
        raise HTTPException(400, 'ข้อมูลยืนยันยาวเกินกำหนด')
    return fields


def create_app(service, settings, auth_client=None, gateway=None):
    auth = auth_client or SupabaseAuth(settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            for resource in (_app.state.gateway, auth):
                close = getattr(resource, 'close', None)
                if callable(close):
                    try:
                        close()
                    except Exception as exc:  # noqa: BLE001 - best-effort shutdown cleanup
                        LOG.warning('Shutdown close failed (%s)', type(exc).__name__)

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.settings = settings
    app.state.sessions = {}
    app.state.limits = {'public': OrderedDict(), 'admin': OrderedDict(), 'store': OrderedDict(), 'webhook': OrderedDict()}
    sessions_lock = Lock()
    limits_lock = Lock()
    app.state.gateway = gateway
    static_dir = Path(__file__).parent / 'static'
    if static_dir.is_dir():
        app.mount('/static', StaticFiles(directory=str(static_dir)), name='static')
    templates = Jinja2Templates(directory=str(Path(__file__).parent / 'templates'))
    templates.env.filters['credits'] = lambda n: format(Decimal(n or 0) / UNITS, 'f')
    templates.env.filters['baht'] = lambda satang: format(Decimal(satang or 0) / 100, '.2f')
    templates.env.filters['thai_datetime'] = thai_datetime
    templates.env.filters['audit_action'] = audit_action
    templates.env.filters['audit_details'] = audit_details
    templates.env.filters['web_status'] = web_status
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(getattr(settings, 'allowed_hosts', ('localhost', '127.0.0.1'))))

    def session(request, required=True):
        key = request.cookies.get('admin_session', '')
        now = time.time()
        with sessions_lock:
            current = app.state.sessions.get(key)
            if not current or current.expires < now:
                app.state.sessions.pop(key, None)
                current = None
        if not current:
            if required:
                raise HTTPException(401, 'กรุณาเข้าสู่ระบบ')
            return None
        if required:
            if not current.subject or current.subject not in settings.web_admin_subjects:
                with sessions_lock:
                    app.state.sessions.pop(key, None)
                raise HTTPException(401, 'ไม่มีสิทธิ์แอดมิน')
            if current.verified_until <= now:
                try:
                    subject = auth.verify(current.token)
                except Exception:  # noqa: BLE001 - fail closed without leaking auth provider errors.
                    with sessions_lock:
                        app.state.sessions.pop(key, None)
                    raise HTTPException(401, 'กรุณาเข้าสู่ระบบใหม่') from None
                if subject != current.subject or subject not in settings.web_admin_subjects:
                    with sessions_lock:
                        app.state.sessions.pop(key, None)
                    raise HTTPException(401, 'ไม่มีสิทธิ์แอดมิน')
                refreshed = Session(
                    current.csrf, current.expires, current.token, current.subject,
                    min(current.expires, now + _AUTH_VERIFY_TTL_SECONDS),
                )
                with sessions_lock:
                    stored = app.state.sessions.get(key)
                    if stored is None or stored.expires < now:
                        raise HTTPException(401, 'กรุณาเข้าสู่ระบบ')
                    if stored == current:
                        app.state.sessions[key] = refreshed
                        current = refreshed
                    else:
                        current = stored
        return current

    def limited(key, maximum=30, window=60, bucket='admin'):
        with limits_lock:
            now = time.time()
            store = app.state.limits.setdefault(bucket, OrderedDict())
            entry = store.get(key)
            if entry is not None:
                expires, count = entry
                if expires <= now:
                    store.pop(key, None)
                    store[key] = (now + window, 1)
                    return
                store[key] = (expires, count + 1)
                store.move_to_end(key)
                if count >= maximum:
                    raise HTTPException(429, 'ทำรายการถี่เกินไป กรุณารอสักครู่')
                return
            if len(store) >= 5000:
                expired = [k for k, v in list(store.items()) if v[0] <= now]
                for k in expired:
                    store.pop(k, None)
                while len(store) >= 5000:
                    store.popitem(last=False)
            store[key] = (now + window, 1)

    def view(request, title, template='admin.html', active_nav='', **data):
        current = session(request, required=False)
        return templates.TemplateResponse(request=request, name=template, context={
            'title': title, 'csrf': current.csrf if current else '',
            'authenticated': bool(current and current.subject),
            'active_nav': active_nav, **data})

    def new_session(response, token='', subject=''):
        now = time.time()
        ttl = 1800 if token else 600
        with sessions_lock:
            active = {k: v for k, v in app.state.sessions.items() if v.expires > now}
            if len(active) >= 2000:
                anonymous = [(key, value) for key, value in active.items() if not value.subject]
                if not anonymous:
                    raise HTTPException(503, 'กรุณาลองใหม่ภายหลัง')
                oldest = min(anonymous, key=lambda pair: pair[1].expires)[0]
                active = {key: value for key, value in active.items() if key != oldest}
            key = secrets.token_urlsafe(32)
            current = Session(secrets.token_urlsafe(32), now + ttl, token, subject)
            app.state.sessions = {**active, key: current}
        response.set_cookie('admin_session', key, secure=settings.public_base_url.startswith('https://'),
            httponly=True, samesite='strict', max_age=ttl, path='/')
        return current

    async def form(request, required=True):
        current = await asyncio.to_thread(session, request, required)
        limited(('action', _client_ip(request)), 60, bucket='admin' if required else 'public')
        values = await request.form(max_files=1, max_fields=520, max_part_size=262144)
        if not current or not secrets.compare_digest(str(values.get('csrf', '')), current.csrf):
            raise HTTPException(403, 'รหัสยืนยันหมดอายุ กรุณาโหลดหน้าใหม่')
        return current, values

    @app.middleware('http')
    async def security(request, call_next):
        public_base = str(getattr(settings, 'public_base_url', '') or '')
        if request.method in ('POST', 'PUT', 'PATCH'):
            raw_cl = request.headers.get('content-length')
            if raw_cl is not None:
                try:
                    cl = int(raw_cl)
                except ValueError:
                    cl = -1
                if cl < 0:
                    return _apply_security_headers(_error_text_or_json(request, 'Invalid Content-Length', 400), public_base)
                if cl > 300_000:
                    return _apply_security_headers(_payload_too_large(request), public_base)
        if request.method == 'POST':
            data = bytearray()
            try:
                async for chunk in request.stream():
                    if len(data) + len(chunk) > 300_000:
                        return _apply_security_headers(_payload_too_large(request), public_base)
                    data.extend(chunk)
            except ClientDisconnect:
                return _apply_security_headers(_error_text_or_json(request, 'Client disconnected', 400), public_base)
            request._body = bytes(data)
        response = await call_next(request)
        is_static = request.method in ('GET', 'HEAD') and request.url.path.startswith('/static/')
        return _apply_security_headers(response, public_base, cache_static=is_static)

    @app.exception_handler(HTTPException)
    async def error(request, exc):
        if request.url.path.startswith(('/webhooks/', '/api/')):
            return JSONResponse({'ok': False, 'error': exc.detail}, status_code=exc.status_code)
        if exc.status_code == 401 and request.method == 'GET' and request.url.path != '/login':
            return RedirectResponse('/login', status_code=303)
        if request.url.path == '/login' and exc.status_code == 401:
            existing = session(request, required=False)
            if existing is None:
                temp = PlainTextResponse('')
                current = new_session(temp)
                response = templates.TemplateResponse(request=request, name='login.html', context={
                    'title': 'เข้าสู่ระบบ', 'csrf': current.csrf, 'authenticated': False, 'error': exc.detail})
                response.headers['set-cookie'] = temp.headers['set-cookie']
            else:
                response = view(request, 'เข้าสู่ระบบ', template='login.html', error=exc.detail)
        else:
            response = view(request, 'ทำรายการไม่สำเร็จ', error=exc.detail)
        response.status_code = exc.status_code
        return response

    @app.post('/webhooks/payment-paid')
    async def payment_paid_webhook(request: Request):
        limited(('webhook', _client_ip(request)), 120, 60, bucket='webhook')
        expected_secret = str(getattr(settings, 'payment_gateway_webhook_secret', '') or '')
        raw_body = await request.body()
        _verify_webhook_auth(request, raw_body, expected_secret)
        try:
            body = json.loads(raw_body.decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            raise HTTPException(400, 'Invalid JSON payload') from None
        if not isinstance(body, dict) or body.get('event') != 'order.paid':
            return JSONResponse({'ok': True, 'ignored': True})
        order = body.get('order')
        if not isinstance(order, dict) or not order.get('id'):
            raise HTTPException(400, 'Missing order.id')
        paid_at = _parse_iso_utc(order.get('paid_at'))
        result = await asyncio.to_thread(
            service.complete_gateway_topup,
            str(order['id']),
            paid_at=paid_at,
        )
        return JSONResponse({'ok': True, 'result': result})

    @app.exception_handler(DomainError)
    async def domain_error(request, exc):
        if request.url.path.startswith(('/webhooks/', '/api/')):
            status = 409 if _is_platform_conflict(exc) else 400
            return JSONResponse({'ok': False, 'error': str(exc)}, status_code=status)
        response = view(request, 'ทำรายการไม่สำเร็จ', error='ข้อมูลไม่ถูกต้อง ยอดเปลี่ยน หรือสถานะรายการเปลี่ยนแล้ว กรุณาตรวจสอบอีกครั้ง')
        response.status_code = 400
        return response

    def require_store_api_key(request: Request) -> None:
        expected = str(getattr(settings, 'store_api_key', '') or '')
        provided = request.headers.get('X-Store-API-Key', '')
        if not expected or not secrets.compare_digest(provided, expected):
            raise HTTPException(401, 'Invalid store API key')

    def get_gateway():
        if app.state.gateway is not None:
            return app.state.gateway
        if getattr(settings, 'payment_gateway_configured', False):
            app.state.gateway = PaymentGatewayClient(
                settings.payment_gateway_url,
                settings.payment_gateway_api_key,
                source=getattr(settings, 'payment_gateway_source', 'TEAM_MAIL'),
                callback_url=getattr(settings, 'payment_gateway_callback_url', ''),
            )
            return app.state.gateway
        raise HTTPException(503, 'Payment gateway is not configured')

    @app.get('/api/v1/store/catalog')
    async def store_catalog(request: Request):
        limited(('store-read', _client_ip(request)), 120, 60, bucket='store')
        require_store_api_key(request)
        price_units = await asyncio.to_thread(service.get_price)
        available_emails = await asyncio.to_thread(service.get_stock)
        rate_satang = await asyncio.to_thread(service.get_bank_rate_satang)
        return JSONResponse({
            'ok': True,
            'price_units': price_units,
            'available_emails': available_emails,
            'bank_rate_satang': rate_satang,
        })

    @app.post('/api/v1/store/users/sync')
    async def store_sync_user(request: Request):
        limited(('store-write', _client_ip(request)), 60, 60, bucket='store')
        require_store_api_key(request)
        body = _parse_json_object(await request.body())
        user_id = _strict_json_int(body.get('user_id'), 'user_id')
        name = str(body.get('name', '') or '')[:256]
        try:
            user = await asyncio.to_thread(service.ensure_user, user_id, name, platform='web')
        except DomainError as exc:
            if _is_platform_conflict(exc):
                raise HTTPException(409, str(exc)) from None
            raise
        return JSONResponse({'ok': True, 'user': user})

    @app.get('/api/v1/store/users/{user_id}')
    async def store_get_user(request: Request, user_id: int):
        limited(('store-read', _client_ip(request)), 120, 60, bucket='store')
        require_store_api_key(request)
        user = await asyncio.to_thread(service.get_user, user_id)
        if (user.get('platform') or 'telegram') != 'web':
            raise HTTPException(409, 'User ID belongs to another platform')
        history = await asyncio.to_thread(service.history, user_id)
        return JSONResponse({'ok': True, 'user': user, 'history': history})

    @app.post('/api/v1/store/orders')
    async def store_create_order(request: Request):
        limited(('store-write', _client_ip(request)), 60, 60, bucket='store')
        require_store_api_key(request)
        body = _parse_json_object(await request.body())
        user_id = _strict_json_int(body.get('user_id'), 'user_id')
        quantity = _strict_json_int(body.get('quantity'), 'quantity')
        req_key = str(body.get('request_key', '') or '').strip()
        expected_price = body.get('expected_price_units')
        if expected_price is not None:
            expected_price = _strict_json_int(expected_price, 'expected_price_units')
        user = await asyncio.to_thread(service.get_user, user_id)
        if (user.get('platform') or 'telegram') != 'web':
            raise HTTPException(409, 'User ID belongs to another platform')
        try:
            order = await asyncio.to_thread(
                service.purchase,
                user_id,
                quantity,
                req_key,
                expected_price_units=expected_price,
                include_emails=True,
                platform='web',
            )
        except DomainError as exc:
            if _is_platform_conflict(exc):
                raise HTTPException(409, str(exc)) from None
            raise
        return JSONResponse({'ok': True, 'order': order}, status_code=201)

    @app.post('/api/v1/store/topups')
    async def store_create_topup(request: Request):
        limited(('store-write', _client_ip(request)), 30, 60, bucket='store')
        require_store_api_key(request)
        gw = get_gateway()
        body = _parse_json_object(await request.body())
        user_id = _strict_json_int(body.get('user_id'), 'user_id')
        method = str(body.get('payment_method', 'BANK_TRANSFER')).upper()
        if method not in ('BANK_TRANSFER', 'USDT_BEP20'):
            raise HTTPException(400, 'Unsupported payment_method')
        customer_ip = _extract_customer_ip(request, body)
        amount_baht = _parse_store_whole_baht(body.get('amount_baht', 0)) if method == 'BANK_TRANSFER' else None
        amount_usdt = _parse_store_usdt(body.get('amount_usdt')) if method == 'USDT_BEP20' else None
        try:
            await asyncio.to_thread(service.ensure_user, user_id, str(body.get('name', '') or '')[:256], platform='web')
        except DomainError as exc:
            if _is_platform_conflict(exc):
                raise HTTPException(409, str(exc)) from None
            raise
        order_ref = f'WEB-{user_id}-{secrets.token_hex(4).upper()}'
        desc = str(body.get('description', f'Web topup {user_id}') or '')[:200]
        try:
            if method == 'BANK_TRANSFER':
                gw_order = await asyncio.to_thread(
                    gw.create_order,
                    user_id=user_id,
                    payment_method='BANK_TRANSFER',
                    order_type='CREDIT_TOPUP',
                    amount_baht=amount_baht,
                    customer_ip=customer_ip,
                    description=desc,
                    order_ref=order_ref,
                )
                unique_str = str(gw_order.get('uniqueAmountBaht') or gw_order.get('baseAmountBaht') or amount_baht)
                unique_satang = int((Decimal(unique_str) * 100).to_integral_value())
                rate_satang = await asyncio.to_thread(service.get_bank_rate_satang)
                credited_units = bank_satang_to_units(unique_satang, rate_satang)
                currency, amount_units = 'THB', 0
            else:
                gw_order = await asyncio.to_thread(
                    gw.create_order,
                    user_id=user_id,
                    payment_method='USDT_BEP20',
                    order_type='CREDIT_TOPUP',
                    amount_usdt=float(amount_usdt),
                    customer_ip=customer_ip,
                    description=desc,
                    order_ref=order_ref,
                )
                unique_str = str(gw_order.get('uniqueAmountUsdt') or amount_usdt)
                unique_satang = None
                amount_units = int((Decimal(unique_str) * CORE_UNITS).to_integral_value())
                credited_units = amount_units
                currency = 'USDT'
        except (InvalidOperation, ValueError, TypeError):
            raise HTTPException(400, 'Invalid topup amount') from None
        except PaymentGatewayError as exc:
            raise HTTPException(_gateway_http_status(exc), str(exc)) from None

        expires_at = _parse_iso_utc(gw_order.get('expires_at'), fallback_minutes=10)
        try:
            topup = await asyncio.to_thread(
                service.create_gateway_topup,
                user_id,
                gateway_order_id=str(gw_order['id']),
                order_ref=str(gw_order.get('order_ref') or order_ref),
                payment_method=method,
                currency=currency,
                amount_satang=unique_satang,
                amount_units=amount_units,
                credited_units=credited_units,
                expires_at=expires_at,
                platform='web',
            )
        except DomainError as exc:
            if _is_platform_conflict(exc):
                raise HTTPException(409, str(exc)) from None
            raise
        return JSONResponse({'ok': True, 'topup': topup, 'gateway_order': gw_order}, status_code=201)

    @app.get('/api/v1/store/topups/{gateway_order_id}/status')
    async def store_topup_status(request: Request, gateway_order_id: str):
        limited(('store-read', _client_ip(request)), 120, 60, bucket='store')
        require_store_api_key(request)
        if not gateway_order_id.strip() or len(gateway_order_id) > 128:
            raise HTTPException(404, 'Top-up not found')
        try:
            local_topup = await asyncio.to_thread(service.get_gateway_topup, gateway_order_id)
        except DomainError:
            raise HTTPException(404, 'Top-up not found') from None
        if (local_topup.get('platform') or 'telegram') != 'web':
            raise HTTPException(404, 'Top-up not found')
        gw = get_gateway()
        try:
            gw_order = await asyncio.to_thread(gw.get_order_status, gateway_order_id)
        except PaymentGatewayError as exc:
            raise HTTPException(502, str(exc)) from None
        status = str(gw_order.get('status', '')).upper()
        result = None
        if status == 'PAID':
            paid_at = _parse_iso_utc(gw_order.get('paid_at'))
            result = await asyncio.to_thread(
                service.complete_gateway_topup,
                gateway_order_id,
                paid_at=paid_at,
            )
        elif status in ('EXPIRED', 'CANCELLED'):
            result = await asyncio.to_thread(service.mark_gateway_topup_status, gateway_order_id, status.lower())
        return JSONResponse({
            'ok': True, 'status': status,
            'gateway_order': _allowlisted_gateway_order(gw_order),
            'result': result,
        })

    @app.post('/api/v1/store/guest-checkout')
    async def store_guest_checkout(request: Request):
        limited(('store-guest', _client_ip(request)), 30, 60, bucket='store')
        require_store_api_key(request)
        gw = get_gateway()
        body = _parse_json_object(await request.body())
        quantity = _strict_json_int(body.get('quantity'), 'quantity')
        max_qty = int(getattr(settings, 'max_order_quantity', 1000) or 1000)
        if not 1 <= quantity <= max_qty:
            raise HTTPException(400, f'Quantity must be between 1 and {max_qty}')
        method = str(body.get('payment_method', 'BANK_TRANSFER')).upper()
        if method not in ('BANK_TRANSFER', 'USDT_BEP20'):
            raise HTTPException(400, 'Unsupported payment_method')
        customer_ip = _extract_customer_ip(request, body)
        stock = await asyncio.to_thread(service.get_stock)
        if stock < quantity:
            raise HTTPException(400, 'Not enough emails available')

        price_units = await asyncio.to_thread(service.get_price)
        total_units = quantity * price_units
        guest_user_id = 8_000_000_000_000_000_000 + secrets.randbelow(1_000_000_000_000_000)
        customer_name = str(body.get('customer_name', 'Web Guest') or 'Web Guest')[:256]
        order_ref = f'GUEST-{quantity}-{secrets.token_hex(4).upper()}'

        try:
            if method == 'BANK_TRANSFER':
                rate_satang = await asyncio.to_thread(service.get_bank_rate_satang)
                exact_baht = (Decimal(total_units) * Decimal(rate_satang)) / (Decimal(CORE_UNITS) * Decimal(100))
                amount_baht = max(1, int(exact_baht.to_integral_value(rounding=ROUND_UP)))
                gw_order = await asyncio.to_thread(
                    gw.create_order,
                    user_id=guest_user_id,
                    payment_method='BANK_TRANSFER',
                    order_type='CREDIT_TOPUP',
                    amount_baht=amount_baht,
                    customer_ip=customer_ip,
                    description=f'Guest {quantity} emails',
                    order_ref=order_ref,
                )
                unique_str = str(gw_order.get('uniqueAmountBaht') or gw_order.get('baseAmountBaht') or amount_baht)
                unique_satang = int((Decimal(unique_str) * 100).to_integral_value())
                currency, amount_units = 'THB', 0
            else:
                exact_usdt = (Decimal(total_units) / Decimal(CORE_UNITS)).quantize(Decimal('0.01'), rounding=ROUND_UP)
                amount_usdt = float(max(Decimal('0.10'), exact_usdt))
                gw_order = await asyncio.to_thread(
                    gw.create_order,
                    user_id=guest_user_id,
                    payment_method='USDT_BEP20',
                    order_type='CREDIT_TOPUP',
                    amount_usdt=amount_usdt,
                    customer_ip=customer_ip,
                    description=f'Guest {quantity} emails',
                    order_ref=order_ref,
                )
                unique_str = str(gw_order.get('uniqueAmountUsdt') or amount_usdt)
                unique_satang = None
                amount_units = int((Decimal(unique_str) * CORE_UNITS).to_integral_value())
                currency = 'USDT'
        except PaymentGatewayError as exc:
            raise HTTPException(_gateway_http_status(exc), str(exc)) from None

        gw_id = str(gw_order['id'])
        try:
            existing_topup = await asyncio.to_thread(service.get_gateway_topup, gw_id)
        except DomainError:
            existing_topup = None
        if existing_topup is not None:
            raise HTTPException(409, 'Active pending order already exists')

        guest_token = secrets.token_urlsafe(32)
        guest_token_hash = hashlib.sha256(guest_token.encode('utf-8')).hexdigest()
        await asyncio.to_thread(service.ensure_user, guest_user_id, customer_name, platform='web')
        expires_at = _parse_iso_utc(gw_order.get('expires_at'), fallback_minutes=10)

        await asyncio.to_thread(
            service.create_gateway_topup,
            guest_user_id,
            gateway_order_id=gw_id,
            order_ref=str(gw_order.get('order_ref') or order_ref),
            payment_method=method,
            currency=currency,
            amount_satang=unique_satang,
            amount_units=amount_units,
            credited_units=total_units,
            expires_at=expires_at,
            platform='web',
            guest_quantity=quantity,
            locked_price_units=price_units,
            guest_token_hash=guest_token_hash,
        )
        return JSONResponse({
            'ok': True,
            'gateway_order_id': gw_id,
            'guest_token': guest_token,
            'order_ref': str(gw_order.get('order_ref') or order_ref),
            'quantity': quantity,
            'total_units': total_units,
            'status': 'PENDING',
            'payment': gw_order,
        }, status_code=201)

    async def _fulfill_paid_guest(topup_row: dict, gateway_order_id: str, quantity: int) -> JSONResponse:
        if topup_row.get('fulfillment_status') == 'needs_review':
            return _paid_needs_review_response(quantity)
        try:
            order = await asyncio.to_thread(
                service.purchase,
                topup_row['user_id'],
                quantity,
                f'guest:{gateway_order_id}',
                include_emails=True,
                platform='web',
                _locked_price_units=topup_row.get('locked_price_units'),
            )
        except DomainError:
            return _paid_needs_review_response(quantity)
        return JSONResponse({'ok': True, 'status': 'PAID', 'quantity': quantity, 'order': order})

    @app.get('/api/v1/store/guest-checkout/{gateway_order_id}')
    async def store_guest_checkout_status(request: Request, gateway_order_id: str):
        limited(('store-read', _client_ip(request)), 120, 60, bucket='store')
        require_store_api_key(request)
        topup = await asyncio.to_thread(service.get_gateway_topup, gateway_order_id)
        if (topup.get('platform') or 'telegram') != 'web':
            raise HTTPException(404, 'Guest order not found')
        _verify_guest_token(request, topup)
        quantity = _guest_quantity_from_topup(topup)
        if topup.get('status') == 'paid':
            return await _fulfill_paid_guest(topup, gateway_order_id, quantity)
        gw = get_gateway()
        try:
            gw_order = await asyncio.to_thread(gw.get_order_status, gateway_order_id)
        except PaymentGatewayError as exc:
            raise HTTPException(502, str(exc)) from None
        status = str(gw_order.get('status', '')).upper()
        if status == 'PENDING':
            return JSONResponse({'ok': True, 'status': 'PENDING', 'quantity': quantity})
        if status in ('EXPIRED', 'CANCELLED'):
            await asyncio.to_thread(service.mark_gateway_topup_status, gateway_order_id, status.lower())
            return JSONResponse({'ok': True, 'status': status, 'quantity': quantity})
        if status != 'PAID':
            return JSONResponse({'ok': True, 'status': status, 'quantity': quantity})

        paid_at = _parse_iso_utc(gw_order.get('paid_at'))
        await asyncio.to_thread(
            service.complete_gateway_topup,
            gateway_order_id,
            paid_at=paid_at,
        )
        refreshed = await asyncio.to_thread(service.get_gateway_topup, gateway_order_id)
        return await _fulfill_paid_guest(refreshed, gateway_order_id, quantity)

    @app.get('/login')
    def login_page(request: Request):
        limited(('login-page', _client_ip(request)), 30, bucket='public')
        existing = session(request, required=False)
        if existing and existing.subject:
            session(request)
            return RedirectResponse('/', status_code=303)
        response = view(request, 'เข้าสู่ระบบ', template='login.html')
        if existing:
            return response
        current = new_session(response)
        # Render again with the CSRF belonging to the newly issued anonymous session.
        rendered = templates.TemplateResponse(request=request, name='login.html', context={
            'title': 'เข้าสู่ระบบ', 'csrf': current.csrf, 'authenticated': False})
        rendered.headers['set-cookie'] = response.headers['set-cookie']
        return rendered

    @app.post('/login')
    async def login_action(request: Request):
        limited(('login', _client_ip(request)), 5, 300, bucket='public')
        _, values = await form(request, False)
        email = str(values.get('email', ''))[:254]
        normalized_email = email.strip().lower()
        if normalized_email:
            limited(('login-email', normalized_email), 5, 300, bucket='public')
        try:
            token, subject = await asyncio.to_thread(auth.login, email, str(values.get('password', ''))[:1024])
            if subject not in settings.web_admin_subjects:
                raise ValueError()
        except Exception:  # noqa: BLE001 - login errors must not expose upstream response contents.
            raise HTTPException(401, 'เข้าสู่ระบบไม่สำเร็จ หรือไม่มีสิทธิ์แอดมิน') from None
        with sessions_lock:
            app.state.sessions.pop(request.cookies.get('admin_session', ''), None)
        response = RedirectResponse('/', status_code=303)
        new_session(response, token, subject)
        return response

    @app.post('/logout')
    async def logout(request: Request):
        await form(request)
        with sessions_lock:
            app.state.sessions.pop(request.cookies.get('admin_session', ''), None)
        response = RedirectResponse('/login', status_code=303)
        response.delete_cookie('admin_session', path='/')
        return response

    @app.get('/')
    def dashboard(request: Request):
        session(request)
        summary = service.summary()
        if hasattr(type(service), 'dashboard_feeds'):
            recent_orders, recent_topups, charts = _build_dashboard_from_feeds(summary, service.dashboard_feeds())
        else:
            recent_orders, recent_topups, charts = _build_dashboard_legacy(service, summary)
        return view(request, 'ภาพรวม', active_nav='dashboard', summary=summary,
                    recent_orders=recent_orders, recent_topups=recent_topups, charts=charts)

    @app.get('/reports')
    def reports(request: Request, period: str = 'today', start_date: str = '', end_date: str = ''):
        session(request)
        today = datetime.now(THAI_TIME).date()
        if period == 'all':
            start, end = None, None
            report = service.sales_report(all_time=True)
        else:
            if period == 'today':
                start = end = today
            elif period == 'yesterday':
                start = end = today - timedelta(days=1)
            elif period in ('7', '30', '90', '365'):
                start, end = today - timedelta(days=int(period) - 1), today
            elif period == 'custom':
                if (len(start_date) != 10 or len(end_date) != 10):
                    raise HTTPException(400, 'กรุณาระบุวันที่เริ่มต้นและสิ้นสุดให้ครบ')
                try:
                    start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
                except ValueError:
                    raise HTTPException(400, 'รูปแบบวันที่ไม่ถูกต้อง') from None
                if start.isoformat() != start_date or end.isoformat() != end_date:
                    raise HTTPException(400, 'รูปแบบวันที่ไม่ถูกต้อง')
                if start > end or end > today or (end - start).days > 365:
                    raise HTTPException(400, 'ช่วงวันที่ไม่ถูกต้อง (เลือกได้สูงสุด 366 วันและห้ามเลือกวันอนาคต)')
            else:
                raise HTTPException(400, 'กรุณาเลือกช่วงเวลาที่ถูกต้อง')
            report = service.sales_report(start, end)
        return view(request, 'รายงานยอดตามช่วงเวลา', active_nav='reports', report=report, period=period,
                    start_date=start.isoformat() if start else '', end_date=end.isoformat() if end else '')

    @app.get('/users')
    def users(request: Request, q: str = '', platform: str = 'all'):
        session(request)
        if platform not in ('all', 'telegram', 'discord', 'web'):
            raise HTTPException(400, 'แพลตฟอร์มไม่ถูกต้อง')
        if hasattr(type(service), 'dashboard_feeds'):
            items = service.list_users(query=q[:100], platform=platform, limit=500)
        elif platform in ('telegram', 'discord', 'web'):
            items = service.list_users(query=q[:100], platform=platform)
        else:
            items = service.list_users(query=q[:100])
        return view(request, 'ผู้ใช้และเครดิต', active_nav='users', users=items, q=q[:100], platform=platform)

    @app.post('/credit/preview')
    async def credit_preview(request: Request):
        _, values = await form(request)
        try:
            user_id = int(values.get('user_id', 0))
        except ValueError:
            raise HTTPException(400, 'รหัสผู้ใช้ไม่ถูกต้อง') from None
        user = await asyncio.to_thread(service.get_user, user_id)
        if not user:
            raise HTTPException(404, 'ไม่พบผู้ใช้')
        old = user['balance_units'] if isinstance(user, dict) else user.balance_units
        number = amount(values.get('amount', ''))
        target = number if values.get('mode') == 'target' else old + number
        reason = str(values.get('reason', '')).strip()
        if target < 0 or not 3 <= len(reason) <= 500:
            raise HTTPException(400, 'ยอดต้องไม่ติดลบ และระบุเหตุผลอย่างน้อย 3 ตัวอักษร')
        return view(request, 'ยืนยันปรับเครดิต', credit={'user_id': user_id, 'old': old, 'target': target,
            'reason': reason, 'key': secrets.token_urlsafe(24)})

    @app.post('/credit/confirm')
    async def credit_confirm(request: Request):
        current, values = await form(request)
        try:
            user_id, target, expected = (int(values[k]) for k in ('user_id', 'target', 'old'))
            reason = str(values.get('reason', '')).strip()
            key = str(values.get('key', ''))
            if user_id <= 0 or target < 0 or not 3 <= len(reason) <= 500 or not 16 <= len(key) <= 100:
                raise ValueError()
            await asyncio.to_thread(service.adjust_credit, 'web:' + current.subject, user_id, target_units=target,
                expected_balance_units=expected, reason=reason, request_key='web:' + key)
        except (ValueError, KeyError):
            raise HTTPException(400, 'ข้อมูลไม่ถูกต้อง หรือยอดเปลี่ยนแล้ว กรุณาตรวจสอบและยืนยันใหม่') from None
        return RedirectResponse('/users', status_code=303)

    @app.get('/inventory')
    def inventory(request: Request, status: str = 'available', q: str = ''):
        session(request)
        if status not in ('available', 'allocated', 'deleted'):
            raise HTTPException(400, 'สถานะไม่ถูกต้อง')
        items = (service.list_emails(status=status, query=q[:100], limit=500)
                 if hasattr(type(service), 'dashboard_feeds')
                 else service.list_emails(status=status, query=q[:100]))
        return view(request, 'คลังอีเมล', active_nav='inventory', inventory=items, status=status, q=q[:100])

    @app.post('/inventory/preview')
    async def import_preview(request: Request):
        _, values = await form(request)
        text = str(values.get('emails', ''))
        upload = values.get('file')
        if upload and getattr(upload, 'filename', ''):
            raw = await upload.read(262145)
            await upload.close()
            if len(raw) > 262144 or not upload.filename.lower().endswith('.txt'):
                raise HTTPException(400, 'รับเฉพาะ .txt ไม่เกิน 256 KB')
            try:
                text += '\n' + raw.decode('utf-8-sig')
            except UnicodeDecodeError:
                raise HTTPException(400, 'ไฟล์ต้องเป็น UTF-8') from None
        if len(text.encode('utf-8')) > 262144:
            raise HTTPException(400, 'ข้อมูลใหญ่เกินกำหนด')
        result = await asyncio.to_thread(service.preview_import, text)
        # Only sanitized emails are round-tripped through the confirmation page.
        emails = result['valid']
        return view(request, 'ตรวจสอบก่อนนำเข้า', imports='\n'.join(emails), import_count=len(emails),
            import_invalid=result['invalid'], import_duplicates=result['duplicates'])

    @app.post('/inventory/import')
    async def import_confirm(request: Request):
        current, values = await form(request)
        result = await asyncio.to_thread(service.import_emails, 'web:' + current.subject, str(values.get('emails', '')))
        return view(request, 'นำเข้าเรียบร้อย', import_result=result)

    @app.post('/inventory/delete-preview')
    async def delete_preview(request: Request):
        _, values = await form(request)
        return view(request, 'ยืนยันลบอีเมล', delete_id=str(values.get('email_id', ''))[:100])

    @app.post('/inventory/delete')
    async def delete_confirm(request: Request):
        current, values = await form(request)
        reason = str(values.get('reason', '')).strip()
        if not 3 <= len(reason) <= 500:
            raise HTTPException(400, 'กรุณาระบุเหตุผล 3–500 ตัวอักษร')
        try:
            email_id = int(values.get('email_id', ''))
            if email_id <= 0:
                raise ValueError()
        except ValueError:
            raise HTTPException(400, 'รหัสรายการไม่ถูกต้อง') from None
        await asyncio.to_thread(service.delete_email, 'web:' + current.subject, email_id, reason)
        return RedirectResponse('/inventory', status_code=303)

    def batch_ids(values):
        raw = values.getlist('email_id')
        if not raw or len(raw) > 500:
            raise HTTPException(400, 'เลือกอีเมล 1–500 รายการ')
        try:
            ids = sorted({int(value) for value in raw})
            if any(value <= 0 or value >= 2**63 for value in ids):
                raise ValueError()
        except (ValueError, TypeError):
            raise HTTPException(400, 'รหัสรายการไม่ถูกต้อง') from None
        return ids

    @app.post('/inventory/bulk-preview')
    async def bulk_preview(request: Request):
        _, values = await form(request)
        ids = batch_ids(values)
        if hasattr(type(service), 'list_available_emails_by_ids'):
            selected = await asyncio.to_thread(service.list_available_emails_by_ids, ids)
        else:
            id_set = set(ids)
            available = await asyncio.to_thread(service.list_emails, status='available')
            selected = [row for row in available if row['id'] in id_set]
        if len(selected) != len(ids):
            raise HTTPException(400, 'มีรายการที่ไม่พร้อมลบ กรุณาโหลดคลังใหม่')
        return view(request, 'ยืนยันลบอีเมลเป็นชุด', bulk_emails=selected)

    @app.post('/inventory/bulk-confirm')
    async def bulk_confirm(request: Request):
        current, values = await form(request)
        ids = batch_ids(values)
        reason = str(values.get('reason', '')).strip()
        if not 3 <= len(reason) <= 500:
            raise HTTPException(400, 'กรุณาระบุเหตุผล 3–500 ตัวอักษร')
        result = await asyncio.to_thread(service.delete_emails, 'web:' + current.subject, ids, reason)
        return view(request, 'ลบอีเมลเรียบร้อย', bulk_result=result)

    @app.get('/orders')
    def orders(request: Request, platform: str = 'all'):
        session(request)
        if platform not in ('all', 'telegram', 'discord', 'web'):
            raise HTTPException(400, 'แพลตฟอร์มไม่ถูกต้อง')
        items = (service.list_orders(platform=platform)
                 if platform in ('telegram', 'discord', 'web')
                 else service.list_orders())
        return view(request, 'คำสั่งซื้อ', active_nav='orders', records=items, platform=platform, orders_page=True)

    @app.get('/topups')
    def topups(request: Request):
        session(request)
        return view(request, 'รายการเติมเงิน', active_nav='topups', records=service.list_topups())

    @app.get('/audit')
    def audit(request: Request):
        session(request)
        return view(request, 'ประวัติแอดมิน', active_nav='audit', records=service.list_audit())

    @app.get('/users/{user_id}/history')
    def history(request: Request, user_id: int):
        session(request)
        records = service.history(user_id)
        groups = [('คำสั่งซื้อ', records.get('orders', [])),
                  ('ประวัติเครดิต', records.get('ledger', [])),
                  ('ประวัติเติมเงิน', records.get('topups', []))]
        return view(request, 'ประวัติผู้ใช้ ' + str(user_id), active_nav='users', history_groups=groups)

    @app.get('/settings')
    def settings_page(request: Request):
        session(request)
        return view(request, 'จัดการรายการและราคา', active_nav='settings', settings_page=True, price=service.get_price(),
            bank_rate_satang=service.get_bank_rate_satang(), payments=service.list_payments())

    @app.post('/manage/preview')
    async def management_preview(request: Request):
        current, values = await form(request)
        action = str(values.get('action', ''))
        reason = str(values.get('reason', '')).strip()
        if action not in ('price', 'bank_rate', 'refund', 'review') or not 3 <= len(reason) <= 500:
            raise HTTPException(400, 'ข้อมูลหรือเหตุผลไม่ถูกต้อง')
        payload = {'action': action, 'reason': reason, 'key': secrets.token_urlsafe(24)}
        payload.update(management_fields(values))
        payload['signature'] = management_signature(settings.session_secret, 'web:' + current.subject, payload)
        return view(request, 'ยืนยันรายการสำคัญ', management=payload)

    @app.post('/manage/confirm')
    async def management_confirm(request: Request):
        current, values = await form(request)
        actor = 'web:' + current.subject
        reason = str(values.get('reason', '')).strip()
        key = str(values.get('key', ''))
        action = values.get('action')
        if not 3 <= len(reason) <= 500 or not 16 <= len(key) <= 100:
            raise HTTPException(400, 'ข้อมูลไม่ถูกต้อง')
        payload = {'action': str(action or ''), 'reason': reason, 'key': key}
        payload.update(management_fields(values))
        signature = str(values.get('signature', ''))
        expected_signature = management_signature(settings.session_secret, actor, payload)
        if not secrets.compare_digest(signature, expected_signature):
            raise HTTPException(400, 'ข้อมูลยืนยันไม่ตรงกับรายการที่ตรวจสอบ')
        try:
            if action == 'price':
                price = amount(payload['price'])
                if price <= 0:
                    raise ValueError()
                await asyncio.to_thread(service.set_price, actor, price, reason)
            elif action == 'bank_rate':
                rate_satang = bank_rate_satang(payload['bank_rate'])
                await asyncio.to_thread(service.set_bank_rate, actor, rate_satang, reason)
            elif action == 'refund':
                await asyncio.to_thread(service.refund_order, actor, payload['order_id'], reason, 'web:' + key)
            elif action == 'review':
                await asyncio.to_thread(service.review_payment, actor, payload['transaction_id'],
                    int(payload['user_id']), reason, 'web:' + key)
            else:
                raise ValueError()
        except (ValueError, TypeError):
            raise HTTPException(400, 'ข้อมูลไม่ถูกต้อง') from None
        return RedirectResponse('/settings', status_code=303)

    return app
