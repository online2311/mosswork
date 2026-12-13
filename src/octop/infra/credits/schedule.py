"""Scheduled wallet maintenance: expiry, holds, cards, payments, and reconciliation."""

from __future__ import annotations

import logging
from typing import Any

from octop.infra.credits.billing import expire_all_due
from octop.infra.credits.cards import CardService, load_card_pepper
from octop.infra.credits.holds import expire_stale_holds, retry_failed_holds
from octop.infra.credits.reconcile import reconciliation_overview
from octop.infra.payments.webhook import sweep_pending
from octop.infra.utils.asyncio import offload

logger = logging.getLogger(__name__)
CREDIT_EXPIRY_JOB_ID = "credit-grant-expiry"
HOLD_EXPIRY_JOB_ID = "credit-hold-expiry"
SETTLEMENT_RETRY_JOB_ID = "credit-settlement-retry"
CARD_EXPIRY_JOB_ID = "credit-card-expiry"
PAYMENT_SWEEP_JOB_ID = "credit-payment-sweep"
RECONCILE_JOB_ID = "credit-reconciliation"


def install_credit_expiry_job(cron_manager: Any, *, server: Any) -> None:
    """Register every billing maintenance job on the process scheduler."""

    async def _expire_grants() -> None:
        if server.services is None:
            return
        count = await offload(expire_all_due, server.services.db)
        if count:
            logger.info("expired credit grants for %s accounts", count)

    async def _expire_holds() -> None:
        if server.services is None:
            return
        count = await offload(expire_stale_holds, server.services.db)
        if count:
            logger.info("expired %s credit holds", count)

    async def _retry_holds() -> None:
        if server.services is None:
            return
        count = await offload(retry_failed_holds, server.services.db)
        if count:
            logger.info("retried %s failed credit settlements", count)

    async def _expire_cards() -> None:
        if server.services is None:
            return
        cards = CardService(
            server.services.db, pepper=load_card_pepper(server.services.secret_repo)
        )
        count = await offload(cards.expire_due)
        if count:
            logger.info("expired %s prepaid cards", count)

    async def _sweep_payments() -> None:
        if server.services is None:
            return
        count = await offload(sweep_pending, server.services.db)
        if count:
            logger.info("closed %s expired recharge orders", count)

    async def _reconcile() -> None:
        if server.services is None:
            return
        report = await offload(
            reconciliation_overview,
            server.services.db,
            campaign_id=None,
            start=None,
            end=None,
        )
        if int(report.get("conservation_error_micro_cny") or 0) != 0:
            logger.warning(
                "credit conservation error %s",
                report.get("conservation_error_micro_cny"),
            )

    jobs = (
        (CREDIT_EXPIRY_JOB_ID, "cron:15 3 * * *", _expire_grants),
        (HOLD_EXPIRY_JOB_ID, "interval:300", _expire_holds),
        (SETTLEMENT_RETRY_JOB_ID, "interval:600", _retry_holds),
        (CARD_EXPIRY_JOB_ID, "cron:30 3 * * *", _expire_cards),
        (PAYMENT_SWEEP_JOB_ID, "interval:60", _sweep_payments),
        (RECONCILE_JOB_ID, "cron:0 * * * *", _reconcile),
    )
    for job_id, trigger, func in jobs:
        cron_manager.schedule_system_job(job_id, trigger=trigger, func=func)
