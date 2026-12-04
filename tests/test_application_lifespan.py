import asyncio
from types import SimpleNamespace

from fastapi import FastAPI

from app import lifecycle


def test_shutdown_waits_for_every_worker_before_closing_voice_client(monkeypatch, caplog):
    async def verify():
        app = FastAPI()
        workers = [asyncio.Event(), asyncio.Event()]
        stopped = []

        async def running(index):
            try:
                workers[index].set()
                await asyncio.Future()
            finally:
                assert not app.state.voice_http.is_closed
                stopped.append(index)

        async def failed():
            raise RuntimeError("private diagnostic detail")

        monkeypatch.setattr(lifecycle, "_maintenance_jobs", lambda: {
            "first": lambda: running(0),
            "failed": failed,
            "last": lambda: running(1),
        })

        async with asyncio.timeout(3):
            async with lifecycle.lifespan(app):
                for worker in workers:
                    await worker.wait()
                assert not app.state.voice_http.is_closed

        assert sorted(stopped) == [0, 1]
        assert app.state.voice_http.is_closed
        assert "Maintenance task stopped: failed" in caplog.text
        assert "private diagnostic detail" not in caplog.text

    asyncio.run(verify())


def test_call_credit_recovery_runs_while_tavus_worker_waits(monkeypatch):
    async def verify():
        from app.services import apple_allowance_scheduler, call_credit_lifecycle
        from app.services import erasure_recovery_service, family_repository
        from app.services import openai_realtime_cleanup_service, runtime_cleanup_service

        loop = asyncio.get_running_loop()
        tavus_started = asyncio.Event()
        credits_swept = asyncio.Event()

        async def parked():
            await asyncio.Future()

        async def tavus():
            tavus_started.set()
            await parked()

        def sweep_credits():
            loop.call_soon_threadsafe(credits_swept.set)

        monkeypatch.setattr(runtime_cleanup_service, "RuntimeCleanupService",
                            lambda: SimpleNamespace(run=tavus))
        monkeypatch.setattr(call_credit_lifecycle.CallCreditLifecycle, "sweep_expired", sweep_credits)
        monkeypatch.setattr(apple_allowance_scheduler, "run_annual_allowances", parked)
        monkeypatch.setattr(erasure_recovery_service, "run_erasure_recovery", parked)
        monkeypatch.setattr(family_repository, "FamilyRepository",
                            lambda: SimpleNamespace(purge_expired=lambda: None))
        monkeypatch.setattr(openai_realtime_cleanup_service, "OpenAIRealtimeCleanupService",
                            lambda: SimpleNamespace(run=parked))

        async with asyncio.timeout(3):
            async with lifecycle.lifespan(FastAPI()):
                await tavus_started.wait()
                await credits_swept.wait()

    asyncio.run(verify())
