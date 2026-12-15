"""HTTP client and poller for the central NethinatService_AutoPayment gateway."""
from __future__ import annotations

import re
from datetime import UTC, datetime
from urllib.parse import quote, urlsplit

import httpx


class PaymentGatewayError(RuntimeError):
    """Safe error without upstream credentials or raw transport secrets."""


def _validate_gateway_url(base_url: str) -> str:
    parsed = urlsplit(base_url.strip())
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Invalid PAYMENT_GATEWAY_URL")
    if parsed.scheme == "https" and parsed.hostname:
        return base_url.strip().rstrip("/")
    if parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost"):
        return base_url.strip().rstrip("/")
    raise ValueError("PAYMENT_GATEWAY_URL must use HTTPS or localhost HTTP")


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
        if not isinstance(api_key, str) or not api_key.strip():
            raise ValueError("PAYMENT_GATEWAY_API_KEY is required")
        if not isinstance(source, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", source):
            raise ValueError("PAYMENT_GATEWAY_SOURCE must be 1-64 alphanumeric, _ or - characters")
        self._api_key = api_key.strip()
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
        raise PaymentGatewayError(str(err)[:300])

    def create_order(
        self,
        *,
        user_id: int | str,
        payment_method: str = "BANK_TRANSFER",
        amount_baht: float | int | None = None,
        amount_usdt: float | int | None = None,
        description: str = "",
        order_ref: str | None = None,
        expiry_minutes: int = 15,
    ) -> dict:
        payload: dict = {
            "source": self.source,
            "paymentMethod": payment_method,
            "userId": str(user_id),
            "expiryMinutes": expiry_minutes,
        }
        if amount_baht is not None:
            payload["amountBaht"] = amount_baht
        if amount_usdt is not None:
            payload["amountUsdt"] = amount_usdt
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


class GatewayPaymentPoller:
    """Reconciles pending GatewayTopup rows against NethinatService_AutoPayment."""

    def __init__(self, client: PaymentGatewayClient, service):
        self.client = client
        self.service = service

    def poll_once(self) -> int:
        pending = self.service.list_pending_gateway_topups()
        updated = 0
        for row in pending:
            order = self.client.get_order_status(row["gateway_order_id"])
            status = str(order.get("status", "")).upper()
            if status == "PAID":
                paid_at = None
                raw_paid = order.get("paid_at")
                if isinstance(raw_paid, str) and raw_paid.strip():
                    try:
                        parsed = datetime.fromisoformat(raw_paid.replace("Z", "+00:00"))
                        if parsed.tzinfo is None:
                            parsed = parsed.replace(tzinfo=UTC)
                        paid_at = parsed.astimezone(UTC)
                    except ValueError:
                        paid_at = None
                self.service.complete_gateway_topup(
                    row["gateway_order_id"],
                    paid_at=paid_at,
                    order_ref=order.get("order_ref"),
                )
                updated += 1
            elif status in ("EXPIRED", "CANCELLED"):
                self.service.mark_gateway_topup_status(row["gateway_order_id"], status.lower())
                updated += 1
        return updated
