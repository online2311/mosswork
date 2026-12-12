"""Daily credit-grant expiry, including accounts that are not currently chatting."""

from __future__ import annotations

import logging
from typing import Any

from octop.infra.credits.billing import expire_all_due
from octop.infra.utils.asyncio import offload

logger = logging.getLogger(__name__)
CREDIT_EXPIRY_JOB_ID = "credit-grant-expiry"


def install_credit_expiry_job(cron_manager: Any, *, server: Any) -> None:
    async def _run() -> None:
        if server.services is None:
            return
        count = await offload(expire_all_due, server.services.db)
        if count:
            logger.info("expired credit grants for %s accounts", count)

    cron_manager.schedule_system_job(
        CREDIT_EXPIRY_JOB_ID,
        trigger="cron:15 3 * * *",
        func=_run,
    )
