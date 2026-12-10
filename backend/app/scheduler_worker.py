"""
Dedicated single-worker scheduler entrypoint for ITSM background tasks
(escalation rules, SLA warnings/breaches, webhook retries, notification outbox recovery).

Runs outside web workers and coordinates via PostgreSQL advisory locking so only one
worker executes scheduler ticks even during overlapping deployments.
"""
from __future__ import annotations

import asyncio
import logging
import signal
import sys

from app.core.config import settings
from app.main import _bg_escalation_scheduler, check_database_connectivity

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("escalation_scheduler.worker")


async def _run_scheduler_forever() -> None:
    settings.validate_required_secrets()
    check_database_connectivity()
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    scheduler_task = asyncio.create_task(_bg_escalation_scheduler())
    stop_wait_task = asyncio.create_task(stop_event.wait())
    logger.info("Dedicated escalation scheduler worker started.")

    try:
        await asyncio.wait(
            {scheduler_task, stop_wait_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
    finally:
        scheduler_task.cancel()
        stop_wait_task.cancel()
        await asyncio.gather(scheduler_task, stop_wait_task, return_exceptions=True)
        logger.info("Dedicated escalation scheduler worker stopped cleanly.")


def main() -> int:
    try:
        asyncio.run(_run_scheduler_forever())
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception:
        logger.exception("Dedicated escalation scheduler worker exited with error.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
