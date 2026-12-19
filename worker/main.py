import asyncio

from arq.connections import RedisSettings
from arq.cron import cron
from sqlalchemy import select

from si.agents import append_event, mark_cancelled
from si.config import settings
from si.db import Run, SessionLocal
from si.quotas import get_redis
from si.retention import purge


async def execute_agent(ctx, run_id: str):
    from si.agents import execute_run

    with SessionLocal() as session:
        run = session.get(Run, run_id)
        if run is None or run.status != "queued":
            return
        try:
            await execute_run(session, run_id)
        except asyncio.CancelledError:
            session.rollback()
            raise


async def purge_expired(ctx):
    return await asyncio.to_thread(purge)


async def process_run(ctx, run_id: str):
    """Online evaluation and run webhooks for a run that reached a final state."""
    from si.events import process_run as follow_up

    with SessionLocal() as session:
        await follow_up(session, run_id)


async def deliver_event(ctx, project_id: str, event: str, data: dict):
    from si.events import dispatch

    with SessionLocal() as session:
        return await dispatch(session, project_id, event, data)


async def check_alerts(ctx):
    from si.events import check_alerts as check

    with SessionLocal() as session:
        return await check(session)


async def push_otlp(ctx):
    from si.otel import push

    with SessionLocal() as session:
        return await push(session, get_redis())


async def startup(ctx):
    settings.validate()
    with SessionLocal() as session:
        runs = session.scalars(
            select(Run).where(Run.status.in_(["queued", "running", "cancelling"]))
        ).all()
        for run in runs:
            if run.status == "running":
                # Never blindly replay a tool which might have executed before a worker crash.
                run.status = "interrupted"
                run.error = "Worker interrupted; inspect persisted events before retrying"
                append_event(run, "interrupted", run.error)
            elif run.status == "cancelling":
                mark_cancelled(run, "running")
            else:
                await ctx["redis"].enqueue_job("execute_agent", run.id,
                                                _job_id=f"recover:{run.id}")
        session.commit()


async def shutdown(ctx):
    await get_redis().aclose()


class WorkerSettings:
    functions = [execute_agent, process_run, deliver_event]
    # arq's unique cron jobs run once even with several workers.
    cron_jobs = [
        # Hourly.
        *([cron(purge_expired, minute=7)]
          if settings.retention_days or settings.audit_retention_days else []),
        cron(check_alerts, minute=set(range(0, 60, 5))),
        *([cron(push_otlp, second=30)] if settings.otlp_endpoint else []),
    ]
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
    on_startup = startup
    on_shutdown = shutdown
    max_tries = 1
    job_timeout = 300
