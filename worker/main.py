import asyncio
import logging
from datetime import timedelta

from arq.connections import RedisSettings
from arq.cron import cron
from redis.exceptions import RedisError
from sqlalchemy import bindparam, or_, select, update

from si.agents import recover_runs, release_browser, run_finished
from si.config import settings
from si.db import Run, SessionLocal, new_id, now
from si.quotas import get_redis
from si.retention import purge

# arq applies this timeout to both the queued and cron delivery jobs.
JOB_TIMEOUT = 300
# Leave time after cancellation for the job to unwind before the lock can expire.
WEBHOOK_LOCK_TTL = JOB_TIMEOUT + 60
log = logging.getLogger("si.worker")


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


async def deliver_webhooks(ctx):
    from si.events import deliver_due

    token = new_id()
    lock = "si:webhook-delivery-lock"
    if not await ctx["redis"].set(lock, token, ex=WEBHOOK_LOCK_TTL, nx=True):
        return 0
    try:
        return await deliver_due(SessionLocal)
    finally:
        await ctx["redis"].eval(
            "if redis.call('get', KEYS[1]) == ARGV[1] then "
            "return redis.call('del', KEYS[1]) else return 0 end",
            1, lock, token)


async def check_alerts(ctx):
    from si.events import check_alerts as check

    with SessionLocal() as session:
        return await check(session)


async def push_otlp(ctx):
    from si.otel import push

    with SessionLocal() as session:
        return await push(session, get_redis())


async def recover(ctx):
    """Settle runs abandoned by dead workers and re-enqueue queued runs whose job was lost."""
    with SessionLocal() as session:
        settled, queued = recover_runs(session)
        for run in settled:
            await release_browser(run)
            await run_finished(session, run)
        for run_id, lease in queued:
            # arq ignores a job ID it has seen recently, so each recovery needs its own.
            try:
                await ctx["redis"].enqueue_job("execute_agent", run_id,
                                               _job_id=f"recover:{run_id}:{new_id()}")
            except (RedisError, OSError):
                log.warning("could not re-enqueue run %s", run_id, exc_info=True)
                session.execute(update(Run).where(
                    Run.id == run_id, Run.status == "queued", Run.lease_expires_at == lease
                ).values(lease_expires_at=None))
                session.commit()
    with SessionLocal() as session:
        retry_before = now() - timedelta(minutes=5)
        pending = session.scalars(select(Run).where(
            # SQLite must see the fixed statuses to use the matching partial index.
            Run.status.in_(bindparam(
                "followup_statuses", ("completed", "failed", "interrupted"),
                expanding=True, literal_execute=True)),
            Run.followup_processed.is_(False),
            or_(Run.followup_attempted_at.is_(None),
                Run.followup_attempted_at < retry_before),
        ).order_by(Run.created_at).limit(100)).all()
        for run in pending:
            await run_finished(session, run)


async def startup(ctx):
    settings.validate()
    await recover(ctx)


async def shutdown(ctx):
    await get_redis().aclose()


class WorkerSettings:
    functions = [execute_agent, process_run, deliver_event, deliver_webhooks]
    # arq's unique cron jobs run once even with several workers. The jobs also claim their work
    # in the database, so an overlap or a retry never duplicates it.
    cron_jobs = [
        cron(recover, second=15),
        cron(deliver_webhooks, second=set(range(0, 60, 15))),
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
    # Keep above events.ONLINE_BUDGET to leave time for follow-up persistence.
    job_timeout = JOB_TIMEOUT
