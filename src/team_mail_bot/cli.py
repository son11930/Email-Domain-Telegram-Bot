"""Process entry points. No service starts until its configuration validates."""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time

from dotenv import load_dotenv

from .config import Settings

LOG = logging.getLogger(__name__)


def build_service(settings):
    from .core import AppService
    from .db import create_session_factory
    return AppService(create_session_factory(settings.database_url),
        price_units=settings.price_units, precision=settings.topup_precision,
        topup_ttl_seconds=settings.topup_ttl_seconds,
        max_order_quantity=settings.max_order_quantity, admin_ids=settings.admin_ids)


def _safe_close(resource, label: str) -> None:
    if resource is None:
        return
    try:
        resource.close()
    except Exception as exc:  # noqa: BLE001 - isolate shutdown cleanup failures.
        LOG.warning('Failed to close %s (%s)', label, type(exc).__name__)


async def _safe_close_bot(bot) -> None:
    if bot is None:
        return
    try:
        await bot.session.close()
    except Exception as exc:  # noqa: BLE001 - isolate shutdown cleanup failures.
        LOG.warning('Failed to close bot session (%s)', type(exc).__name__)


def _dispose_service(service) -> None:
    factory = getattr(service, 'factory', None)
    kw = getattr(factory, 'kw', None)
    bind = kw.get('bind') if isinstance(kw, dict) else None
    if bind is None or not hasattr(bind, 'dispose'):
        return
    try:
        bind.dispose()
    except Exception as exc:  # noqa: BLE001 - isolate engine shutdown failures.
        LOG.warning('Failed to dispose database engine (%s)', type(exc).__name__)


async def _run_payment_step(label: str, fn) -> int:
    try:
        result = await asyncio.to_thread(fn)
        return result if isinstance(result, int) else 0
    except Exception as exc:  # noqa: BLE001 - isolate failures and redact provider details.
        LOG.warning('Payment step %s deferred: %s', label, type(exc).__name__)
        return 0


async def run_bot(settings, service):
    from aiogram import Bot, Dispatcher

    from .payment_gateway import PaymentGatewayClient
    from .slipok import SlipOKClient
    from .telegram_bot import create_router
    bot = slipok = gateway = None
    try:
        bot = Bot(settings.telegram_bot_token)
        slipok = (SlipOKClient(settings.slipok_api_key, settings.slipok_branch_id)
                  if settings.slipok_configured else None)
        gateway = (PaymentGatewayClient(
            settings.payment_gateway_url, settings.payment_gateway_api_key,
            source=settings.payment_gateway_source, callback_url=settings.payment_gateway_callback_url)
            if settings.payment_gateway_configured else None)
        dispatcher = Dispatcher()
        if gateway is not None:
            router = create_router(service, settings, slipok, gateway=gateway)
        elif slipok is not None:
            router = create_router(service, settings, slipok)
        else:
            router = create_router(service, settings)
        dispatcher.include_router(router)
        await dispatcher.start_polling(bot, close_bot_session=False)
    finally:
        await _safe_close_bot(bot)
        _safe_close(slipok, 'slipok client')
        _safe_close(gateway, 'payment gateway client')


async def run_worker(settings, service):
    from aiogram import Bot

    from .payment_gateway import GatewayPaymentPoller, PaymentGatewayClient
    from .payments import BinancePayClient, PaymentPoller
    from .workers import DiscordNotifier, OutboxWorker
    bot = reader = gateway_client = discord = None
    try:
        bot = Bot(settings.telegram_bot_token)
        use_binance = settings.binance_configured or not settings.payment_gateway_configured
        reader = (BinancePayClient(settings.binance_api_key, settings.binance_api_secret,
                                   settings.binance_receiver_id, base_url=settings.binance_base_url)
                  if use_binance else None)
        poller = (PaymentPoller(reader, service, lookback_seconds=settings.payment_lookback_seconds)
                  if reader is not None else None)
        gateway_client = (PaymentGatewayClient(
            settings.payment_gateway_url, settings.payment_gateway_api_key,
            source=settings.payment_gateway_source, callback_url=settings.payment_gateway_callback_url)
            if settings.payment_gateway_configured else None)
        gateway_poller = (GatewayPaymentPoller(gateway_client, service)
                          if gateway_client is not None else None)
        discord = DiscordNotifier(settings.discord_topup_webhook_url, settings.discord_order_webhook_url)
        deliveries = OutboxWorker(service, bot, discord)

        async def payments_loop():
            while True:
                started = time.monotonic()
                await _run_payment_step('expire_topups', lambda: service.expire_topups())
                await _run_payment_step('expire_bank_topups', lambda: service.expire_bank_topups())
                if hasattr(service, 'expire_gateway_topups'):
                    await _run_payment_step('expire_gateway_topups', lambda: service.expire_gateway_topups())
                count = 0
                if poller is not None:
                    count += await _run_payment_step('binance_poll', lambda: poller.poll_once())
                if gateway_poller is not None:
                    count += await _run_payment_step('gateway_poll', lambda: gateway_poller.poll_once())
                LOG.info('Payment reconciliation completed: %d events', count)
                await asyncio.sleep(max(1, settings.poll_seconds - (time.monotonic() - started)))

        async def delivery_loop():
            while True:
                try:
                    count = await deliveries.run_once()
                except Exception as exc:  # noqa: BLE001 - durable jobs remain retryable after outages.
                    LOG.warning('Outbox unavailable: %s', type(exc).__name__)
                    count = 0
                await asyncio.sleep(0 if count else settings.outbox_poll_seconds)

        await asyncio.gather(payments_loop(), delivery_loop())
    finally:
        await _safe_close_bot(bot)
        _safe_close(reader, 'binance client')
        _safe_close(gateway_client, 'payment gateway client')
        _safe_close(discord, 'discord notifier')


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Telegram email wallet and admin panel')
    parser.add_argument('command', choices=('init-db', 'bot', 'worker', 'web'))
    args = parser.parse_args(argv)
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')
    # HTTP request logs contain bearer endpoints and signed payment queries.
    for name in ('httpx', 'httpcore', 'aiogram.event'):
        logging.getLogger(name).setLevel(logging.WARNING)
    try:
        settings = Settings.from_env()
        settings.validate(args.command)
    except ValueError as exc:
        # Our configuration validator emits only static field descriptions.
        print(f'Configuration error: {exc}', file=sys.stderr)
        return 2
    service = None
    try:
        from .logging_utils import protect_logs
        protect_logs(settings)
        service = build_service(settings)
        if args.command == 'init-db':
            from .db import init_db
            init_db(service.factory)
            print('Database schema initialized; application API roles denied by default.')
        elif args.command == 'bot':
            asyncio.run(run_bot(settings, service))
        elif args.command == 'worker':
            asyncio.run(run_worker(settings, service))
        else:
            import uvicorn

            from .admin_web import create_app
            uvicorn.run(
                create_app(service, settings), host=os.getenv('WEB_HOST', '127.0.0.1'),
                port=settings.port, workers=1, access_log=False, log_config=None,
                forwarded_allow_ips=os.getenv('FORWARDED_ALLOW_IPS', '127.0.0.1'),
            )
    except KeyboardInterrupt:
        return 0
    except ValueError:
        # Driver/library ValueError messages can contain raw connection details.
        print('Startup configuration is invalid; check .env.example and field formats.', file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - startup must not print credentials from driver errors.
        print(f'Startup failed ({type(exc).__name__}); check configuration and connectivity.', file=sys.stderr)
        return 1
    finally:
        _dispose_service(service)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
