"""
Standalone background worker process for PersistentTaskQueue.

Run separately from the FastAPI web tier in production:
    python worker.py
and set RUN_EMBEDDED_WORKERS=false on the web server so HTTP/SSE/WS requests
do not compete with background document embedding and workflow execution.
"""

import asyncio
import signal
from dotenv import load_dotenv

load_dotenv()

from database import Base, engine, validate_postgres_pgvector
import migrations
import task_queue


async def run_worker() -> None:
    Base.metadata.create_all(bind=engine)
    migrations.run_migrations(engine)
    if engine.dialect.name == "postgresql":
        validate_postgres_pgvector(engine)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    await task_queue.start_queue_workers()
    print("[WORKER] Standalone worker running. Waiting for tasks...")
    try:
        await stop_event.wait()
    finally:
        await task_queue.stop_queue_workers()


if __name__ == "__main__":
    try:
        asyncio.run(run_worker())
    except KeyboardInterrupt:
        pass
