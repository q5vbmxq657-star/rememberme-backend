"""Own process-level clients and maintenance tasks for the HTTP application."""

import asyncio
import logging
from contextlib import asynccontextmanager

import httpx
from starlette.concurrency import run_in_threadpool


log = logging.getLogger(__name__)


async def _repeat(operation, *, every: int, failure_message: str) -> None:
    while True:
        try:
            await operation()
        except Exception:
            log.error(failure_message)
        await asyncio.sleep(every)


def _maintenance_jobs():
    from app.services.apple_allowance_scheduler import run_annual_allowances
    from app.services.call_credit_lifecycle import CallCreditLifecycle
    from app.services.erasure_recovery_service import run_erasure_recovery
    from app.services.family_repository import FamilyRepository
    from app.services.openai_realtime_cleanup_service import OpenAIRealtimeCleanupService
    from app.services.runtime_cleanup_service import RuntimeCleanupService

    async def recover_runtime():
        await RuntimeCleanupService().run()

    async def sweep_call_credits():
        await run_in_threadpool(CallCreditLifecycle.sweep_expired)

    async def recover_openai():
        await OpenAIRealtimeCleanupService().run()

    async def purge_family():
        await run_in_threadpool(FamilyRepository().purge_expired)

    return {
        "runtime-recovery": lambda: _repeat(recover_runtime, every=5,
                                           failure_message="Runtime cleanup initialization will be retried."),
        "call-credit-recovery": lambda: _repeat(sweep_call_credits, every=5,
                                           failure_message="Call credit cleanup will be retried."),
        "profile-erasure": run_erasure_recovery,
        "openai-realtime-recovery": lambda: _repeat(recover_openai, every=5,
                                                  failure_message="OpenAI cleanup initialization will be retried."),
        "family-retention": lambda: _repeat(purge_family, every=60,
                                           failure_message="Family invitation cleanup will be retried."),
        "annual-allowances": run_annual_allowances,
    }


@asynccontextmanager
async def lifespan(app):
    async with httpx.AsyncClient(timeout=httpx.Timeout(12, connect=5),
                                 follow_redirects=False, trust_env=False) as voice_http:
        app.state.voice_http = voice_http
        workers = []
        try:
            for name, run in _maintenance_jobs().items():
                workers.append(asyncio.create_task(run(), name=name))
            yield
        finally:
            for worker in workers:
                worker.cancel()
            results = await asyncio.gather(*workers, return_exceptions=True)
            for worker, result in zip(workers, results):
                if isinstance(result, Exception):
                    log.error("Maintenance task stopped: %s", worker.get_name())
