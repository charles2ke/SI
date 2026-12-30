"""The real SI API for the SDK's contract tests: SQLite, in-memory Redis, mock provider."""

import asyncio
import json
import socket
import sys
import tempfile
import time
from pathlib import Path

import uvicorn
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "api" / "tests"))

from conftest import FakeRedis  # noqa: E402

from si import main  # noqa: E402
from si.agents import execute_run  # noqa: E402
from si.auth import hash_key  # noqa: E402
from si.db import APIKey, Base, Project, get_session  # noqa: E402
from si.events import sign  # noqa: E402
from si.quotas import get_redis  # noqa: E402

redis = FakeRedis()
tasks = set()

with tempfile.TemporaryDirectory() as folder:
    engine = create_engine(f"sqlite:///{folder}/si.db", connect_args={"timeout": 30})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    with sessions() as session:
        session.add(Project(id="p", name="Contract"))
        session.flush()
        session.add_all(APIKey(project_id="p", name=role, role=role, key_hash=hash_key(role))
                        for role in ("admin", "viewer"))
        session.commit()

    def get_test_session():
        with sessions() as session:
            yield session

    async def run_in_process(run_id):
        """Stands in for the queue and worker."""
        async def work():
            await asyncio.sleep(0.2)
            with sessions() as session:
                await execute_run(session, run_id, redis=redis)
        task = asyncio.create_task(work())
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    main.enqueue_run = run_in_process
    main.app.dependency_overrides[get_session] = get_test_session
    main.app.dependency_overrides[get_redis] = lambda: redis
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(socket.SOMAXCONN)
    timestamp, body = str(int(time.time())), '{"event":"run.completed","note":"é"}'
    print(json.dumps({
        "url": f"http://127.0.0.1:{listener.getsockname()[1]}",
        "webhook": {"timestamp": timestamp, "body": body,
                    "signature": sign("contract", timestamp, body.encode())},
    }), flush=True)
    # The schema already exists, so startup migrations are skipped.
    uvicorn.Server(uvicorn.Config(main.app, lifespan="off", log_level="warning")).run([listener])
