"""HTTP client and poller for the central NethinatService_AutoPayment gateway."""
from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from urllib.parse import quote, urlsplit

import httpx

LOG = logging.getLogger(__name__)
_VALID_ORDER_TYPES = frozenset({"CREDIT_TOPUP", "ITEM"})


class PaymentGatewayError(RuntimeError):
    """Safe error without upstream credentials or raw transport secrets."""

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def _validate_gateway_url(base_url: str) -> str:
    parsed = urlsplit(base_url.strip())
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Invalid PAYMENT_GATEWAY_URL")
    if parsed.scheme == "https" and parsed.hostname:
        return base_url.strip().rstrip("/")
    if parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost"):
        return base_url.strip().rstrip("/")
    raise ValueError("PAYMENT_GATEWAY_URL must use HTTPS or localhost HTTP")


def normalize_gateway_api_key(api_key: str, source: str = "TEAM_MAIL") -> str:
    """Strip <SOURCE>:/ADMIN: prefix so X-API-Key matches NethinatService_AutoPayment."""
    if not isinstance(api_key, str) or not api_key.strip():
        raise ValueError("PAYMENT_GATEWAY_API_KEY is required")
    raw = api_key.strip()
    if ":" in raw:
        prefix, rest = raw.split(":", 1)
        clean_prefix, clean_rest = prefix.strip().upper(), rest.strip()
        if clean_rest and clean_prefix in {source.strip().upper(), "ADMIN"}:
            return clean_rest
    return raw


def _bound_baht_int(value: int, field_name: str) -> int:
    if type(value) is not int or not 0 <= value <= 20:
        raise ValueError(f"{field_name} must be an integer between 0 and 20")
    return value


def _whole_baht_int(value: float | Decimal | str) -> int:
    if type(value) is bool:
        raise ValueError("amount_baht must be a whole integer Baht amount")
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError("amount_baht must be a whole integer Baht amount") from None
    if not dec.is_finite() or dec < 1 or dec > 1_000_000 or dec != dec.to_integral_value():
        raise ValueError("amount_baht must be a whole integer Baht amount")
    return int(dec)


def _parse_paid_at(raw_paid: object) -> datetime | None:
    if not isinstance(raw_paid, str) or not raw_paid.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw_paid.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


class PaymentGatewayClient:
    """Synchronous httpx client for NethinatService_AutoPayment (/api/v1)."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        source: str = "TEAM_MAIL",
        callback_url: str = "",
        timeout: float = 15.0,
        client: httpx.Client | None = None,
    ):
        self._base_url = _validate_gateway_url(base_url)
        if not isinstance(source, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", source):
            raise ValueError("PAYMENT_GATEWAY_SOURCE must be 1-32 alphanumeric, _ or - characters")
        self._api_key = normalize_gateway_api_key(api_key, source)
        self.source = source
        self.callback_url = callback_url.strip()
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=timeout, follow_redirects=False)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _request(self, method: str, path: str, *, json: dict | None = None, auth: bool = True) -> dict:
        headers = {"X-API-Key": self._api_key} if auth else {}
        url = f"{self._base_url}{path}"
        try:
            response = self._client.request(method, url, json=json, headers=headers)
        except httpx.HTTPError:
            raise PaymentGatewayError("Payment gateway connection failed; retry later") from None
        try:
            body = response.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        if 200 <= response.status_code < 300 and body.get("success") is True:
            data = body.get("data")
            return data if isinstance(data, dict) else {}
        err = body.get("error") or f"Payment gateway returned HTTP {response.status_code}"
        raise PaymentGatewayError(str(err)[:300], status_code=response.status_code)

    def create_order(
        self,
        *,
        user_id: int | str,
        payment_method: str = "BANK_TRANSFER",
        order_type: str = "CREDIT_TOPUP",
        amount_baht: Decimal | float | None = None,
        amount_usdt: float | Decimal | None = None,
        customer_ip: str | None = None,
        max_discount_baht: int | None = None,
        max_surcharge_baht: int | None = None,
        description: str = "",
        order_ref: str | None = None,
        expiry_minutes: int = 10,
    ) -> dict:
        normalized_type = str(order_type).strip().upper()
        if normalized_type not in _VALID_ORDER_TYPES:
            raise ValueError("order_type must be CREDIT_TOPUP or ITEM")
        payload: dict = {
            "source": self.source,
            "paymentMethod": payment_method,
            "orderType": normalized_type,
            "userId": str(user_id),
            "expiryMinutes": expiry_minutes,
        }
        if payment_method == "BANK_TRANSFER":
            payload["amountMode"] = "WHOLE_BAHT"
        if amount_baht is not None:
            payload["amountBaht"] = _whole_baht_int(amount_baht)
        if amount_usdt is not None:
            payload["amountUsdt"] = float(amount_usdt)
        if isinstance(customer_ip, str) and customer_ip.strip():
            payload["customerIp"] = customer_ip.strip()[:64]
        if max_discount_baht is not None:
            payload["maxDiscountBaht"] = _bound_baht_int(max_discount_baht, "max_discount_baht")
        if max_surcharge_baht is not None:
            payload["maxSurchargeBaht"] = _bound_baht_int(max_surcharge_baht, "max_surcharge_baht")
        if description:
            payload["description"] = description[:200]
        if order_ref:
            payload["orderRef"] = order_ref
        if self.callback_url:
            payload["callbackUrl"] = self.callback_url
        data = self._request("POST", "/orders", json=payload)
        order = data.get("order")
        if not isinstance(order, dict) or not order.get("id"):
            raise PaymentGatewayError("Payment gateway returned malformed order payload")
        return order

    def get_order_status(self, gateway_order_id: str) -> dict:
        if not isinstance(gateway_order_id, str) or not gateway_order_id.strip():
            raise ValueError("Invalid gateway order ID")
        data = self._request("GET", f"/orders/{quote(gateway_order_id.strip(), safe='')}/status")
        order = data.get("order")
        if not isinstance(order, dict) or not order.get("status"):
            raise PaymentGatewayError("Payment gateway returned malformed status payload")
        return order

    def cancel_order(self, gateway_order_id: str) -> dict:
        if not isinstance(gateway_order_id, str) or not gateway_order_id.strip():
            raise ValueError("Invalid gateway order ID")
        data = self._request("POST", f"/orders/{quote(gateway_order_id.strip(), safe='')}/cancel")
        order = data.get("order")
        return order if isinstance(order, dict) else {}

    def verify_slip(self, gateway_order_id: str, qr_payload: str) -> dict:
        if not isinstance(gateway_order_id, str) or not gateway_order_id.strip():
            raise ValueError("Invalid gateway order ID")
        if not isinstance(qr_payload, str) or not qr_payload.strip():
            raise ValueError("Slip QR payload is required")
        return self._request(
            "POST",
            f"/orders/{quote(gateway_order_id.strip(), safe='')}/verify-slip",
            json={"qrPayload": qr_payload.strip()},
        )

    def get_rates(self) -> dict:
        return self._request("GET", "/rates", auth=False)


def _is_past_expiry(raw_expires_at: object) -> bool:
    if isinstance(raw_expires_at, datetime):
        parsed = (raw_expires_at.replace(tzinfo=UTC) if raw_expires_at.tzinfo is None
                  else raw_expires_at.astimezone(UTC))
    else:
        parsed = _parse_paid_at(raw_expires_at)
    return parsed is not None and parsed <= datetime.now(UTC)


class GatewayPaymentPoller:
    """Reconciles pending GatewayTopup rows against NethinatService_AutoPayment."""

    def __init__(self, client: PaymentGatewayClient, service):
        self.client = client
        self.service = service

    def _reconcile_row(self, row: dict) -> bool:
        try:
            order = self.client.get_order_status(row["gateway_order_id"])
        except PaymentGatewayError as exc:
            if exc.status_code in (404, 410) and _is_past_expiry(row.get("expires_at")):
                self.service.mark_gateway_topup_status(row["gateway_order_id"], "expired")
                return True
            raise
        status = str(order.get("status", "")).upper()
        if status == "PAID":
            self.service.complete_gateway_topup(
                row["gateway_order_id"],
                paid_at=_parse_paid_at(order.get("paid_at")),
                order_ref=order.get("order_ref"),
            )
            return True
        terminal = {"EXPIRED": "expired", "CANCELLED": "cancelled", "FAILED": "failed", "REFUNDED": "cancelled"}
        if status in terminal:
            self.service.mark_gateway_topup_status(row["gateway_order_id"], terminal[status])
            return True
        return False

    def poll_once(self) -> int:
        pending = self.service.list_pending_gateway_topups()
        updated = 0
        for row in pending:
            try:
                if self._reconcile_row(row):
                    updated += 1
            except Exception as exc:  # noqa: BLE001 - isolate one failing order from others.
                LOG.warning(
                    "Gateway top-up poll deferred for %s (%s, status=%s)",
                    row.get("gateway_order_id"),
                    type(exc).__name__,
                    getattr(exc, "status_code", None),
                )
        return updated
