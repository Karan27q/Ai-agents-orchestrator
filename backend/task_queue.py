"""
Enhanced async task queue with:
- Database persistence (tasks survive server restarts)
- Retry logic with exponential backoff
- Timeout handling
- Dead-letter queue for failed tasks
- Progress tracking & webhooks
"""

import asyncio
import json
import threading
import traceback
import time
import weakref
from typing import Callable, Coroutine, Any, Optional, Dict
from datetime import datetime, timedelta
import os
import httpx

from sqlalchemy import or_, and_
from sqlalchemy.orm import Session
import models
from database import SessionLocal, get_db_context
import url_safety

WORKER_COUNT = int(os.getenv("TASK_QUEUE_WORKERS", "2"))
POLL_INTERVAL_SECONDS = float(os.getenv("TASK_QUEUE_POLL_INTERVAL", "5.0"))
RETRY_BASE_DELAY = 5  # seconds
MAX_RETRY_DELAY = 300  # 5 minutes max between retries


class NonRetryableTaskError(Exception):
    """Raised by task handlers for permanent errors that should skip retries."""


class PersistentTaskQueue:
    """Database-backed task queue with retry and timeout handling."""
    
    def __init__(self):
        self.http_client: Optional[httpx.AsyncClient] = None
        self._wake_events: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Event]" = weakref.WeakKeyDictionary()
        self._wake_lock = threading.Lock()

    def _get_wake_event(self) -> Optional[asyncio.Event]:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        with self._wake_lock:
            ev = self._wake_events.get(loop)
            if ev is None:
                ev = asyncio.Event()
                self._wake_events[loop] = ev
            return ev

    def notify_workers(self) -> None:
        ev = self._get_wake_event()
        if ev is not None:
            ev.set()
    
    async def get_http_client(self) -> httpx.AsyncClient:
        """Get or create HTTP client for webhook delivery."""
        if self.http_client is None or self.http_client.is_closed:
            self.http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(10.0),
                limits=httpx.Limits(max_connections=50),
            )
        return self.http_client
    
    async def enqueue_task(
        self,
        task_type: str,
        payload: Dict[str, Any],
        max_retries: int = 3,
        timeout_seconds: int = 300,
        webhook_url: Optional[str] = None,
        workflow_run_id: Optional[int] = None,
        document_id: Optional[int] = None,
        organization_id: Optional[int] = None,
        created_by: Optional[int] = None,
    ) -> int:
        """
        Enqueue a new task with persistence.
        
        Returns: task_id (for monitoring)
        """
        if webhook_url:
            await url_safety.async_validate_outbound_url(webhook_url)

        def _insert() -> int:
            db = SessionLocal()
            try:
                task = models.QueueTask(
                    task_type=task_type,
                    payload=json.dumps(payload),
                    status="pending",
                    max_retries=max_retries,
                    timeout_seconds=timeout_seconds,
                    webhook_url=webhook_url,
                    workflow_run_id=workflow_run_id,
                    document_id=document_id,
                    organization_id=organization_id,
                    created_by=created_by,
                )
                db.add(task)
                db.commit()
                db.refresh(task)
                return task.id
            finally:
                db.close()

        task_id = await asyncio.to_thread(_insert)
        self.notify_workers()
        print(f"[QUEUE] Task {task_id} ({task_type}) enqueued")
        return task_id
    
    async def _send_webhook(
        self,
        webhook_url: str,
        event_type: str,
        task_id: int,
        data: Dict[str, Any],
    ) -> bool:
        """Send webhook notification for task progress/completion."""
        try:
            await url_safety.async_validate_outbound_url(webhook_url)
            client = await self.get_http_client()
            payload = {
                "event": event_type,
                "task_id": task_id,
                "timestamp": datetime.utcnow().isoformat(),
                **data,
            }
            response = await url_safety.safe_request(
                client,
                "POST",
                webhook_url,
                json=payload,
                timeout=10.0,
            )
            return response.status_code < 400
        except Exception as e:
            print(f"[WEBHOOK ERROR] Failed to send webhook to {webhook_url}: {e}")
            return False
    
    async def _update_task_progress(
        self,
        task_id: int,
        progress_percent: int,
        progress_message: str,
    ):
        """Update task progress in database and send webhook if configured."""
        def _update() -> Optional[str]:
            db = SessionLocal()
            try:
                task = db.query(models.QueueTask).filter(models.QueueTask.id == task_id).first()
                if not task:
                    return None
                task.progress_percent = progress_percent
                task.progress_message = progress_message
                db.commit()
                return task.webhook_url
            finally:
                db.close()

        webhook_url = await asyncio.to_thread(_update)
        if webhook_url:
            await self._send_webhook(
                webhook_url,
                "progress",
                task_id,
                {"progress": progress_percent, "message": progress_message},
            )
    
    async def _handle_task_completion(
        self,
        task_id: int,
        result: Any,
    ):
        """Mark task as completed and send webhook."""
        def _complete() -> Optional[str]:
            db = SessionLocal()
            try:
                task = db.query(models.QueueTask).filter(models.QueueTask.id == task_id).first()
                if not task:
                    return None
                task.status = "completed"
                task.completed_at = datetime.utcnow()
                task.result = json.dumps(result) if result is not None else None
                task.progress_percent = 100
                db.commit()
                return task.webhook_url
            finally:
                db.close()

        webhook_url = await asyncio.to_thread(_complete)
        if webhook_url:
            await self._send_webhook(
                webhook_url,
                "completed",
                task_id,
                {"result": result},
            )
        print(f"[QUEUE] Task {task_id} completed successfully")
    
    async def _handle_task_failure(
        self,
        task_id: int,
        error_message: str,
        error_traceback: str,
        retryable: bool = True,
    ):
        """Handle task failure with non-blocking scheduled retry or dead-letter routing."""
        def _fail():
            db = SessionLocal()
            try:
                task = db.query(models.QueueTask).filter(models.QueueTask.id == task_id).first()
                if not task:
                    return None

                task.error_message = error_message
                task.error_traceback = error_traceback
                task.retry_count += 1

                if retryable and task.retry_count < task.max_retries:
                    delay = min(
                        RETRY_BASE_DELAY ** task.retry_count,
                        MAX_RETRY_DELAY,
                    )
                    task.status = "retrying"
                    task.started_at = None
                    task.next_retry_at = datetime.utcnow() + timedelta(seconds=delay)
                    task.progress_message = f"Retry {task.retry_count}/{task.max_retries} in {delay}s"
                    print(f"[QUEUE] Task {task_id} scheduled to retry in {delay}s (attempt {task.retry_count}/{task.max_retries})")
                    db.commit()
                    return None

                task.status = "dead_letter"
                task.next_retry_at = None
                task.completed_at = datetime.utcnow()
                task.progress_message = "Moved to dead-letter queue"
                webhook_url = task.webhook_url
                retries_used = task.retry_count
                print(f"[QUEUE] Task {task_id} moved to dead-letter queue (retryable={retryable}, attempts={retries_used})")
                db.commit()
                return (webhook_url, retries_used) if webhook_url else None
            finally:
                db.close()

        dlq_info = await asyncio.to_thread(_fail)
        if dlq_info:
            webhook_url, retries_used = dlq_info
            await self._send_webhook(
                webhook_url,
                "dead_letter",
                task_id,
                {"error": error_message, "retries": retries_used},
            )

    async def _execute_task(self, task_id: int, timeout_seconds: int, task_func: Callable, *args, **kwargs):
        """Execute a task that has already been atomically claimed by a worker."""
        try:
            # Execute with timeout
            result = await asyncio.wait_for(
                task_func(*args, **kwargs),
                timeout=timeout_seconds,
            )
            await self._handle_task_completion(task_id, result)

        except NonRetryableTaskError as e:
            error_msg = str(e)
            error_tb = traceback.format_exc()
            print(f"[QUEUE] Task {task_id} permanent failure: {error_msg}")
            await self._handle_task_failure(task_id, error_msg, error_tb, retryable=False)

        except asyncio.TimeoutError:
            error_msg = f"Task exceeded timeout of {timeout_seconds}s"
            print(f"[QUEUE] {error_msg}")
            await self._handle_task_failure(task_id, error_msg, "TimeoutError")

        except Exception as e:
            error_msg = str(e)
            error_tb = traceback.format_exc()
            print(f"[QUEUE] Task {task_id} error: {error_msg}")
            await self._handle_task_failure(task_id, error_msg, error_tb)
    
    async def _claim_next_task(self) -> Optional[Dict[str, Any]]:
        """
        Atomically claim the oldest pending task or a retrying task whose backoff has elapsed.

        The conditional UPDATE is what makes this safe with several workers:
        only one of them can flip a given row from "pending"/"retrying" to "running".
        """
        def _claim() -> Optional[Dict[str, Any]]:
            db = SessionLocal()
            try:
                now = datetime.utcnow()
                is_postgres = db.bind is not None and db.bind.dialect.name == "postgresql"
                query = (
                    db.query(models.QueueTask)
                    .filter(
                        or_(
                            models.QueueTask.status == "pending",
                            and_(
                                models.QueueTask.status == "retrying",
                                or_(
                                    models.QueueTask.next_retry_at.is_(None),
                                    models.QueueTask.next_retry_at <= now,
                                ),
                            ),
                        )
                    )
                    .order_by(models.QueueTask.created_at)
                )
                if is_postgres:
                    query = query.with_for_update(skip_locked=True)
                candidate = query.first()
                if not candidate:
                    return None

                task_id = candidate.id
                task_type = candidate.task_type
                payload_raw = candidate.payload
                timeout_seconds = candidate.timeout_seconds or 300

                claimed = (
                    db.query(models.QueueTask)
                    .filter(
                        models.QueueTask.id == task_id,
                        models.QueueTask.status.in_(["pending", "retrying"]),
                    )
                    .update(
                        {"status": "running", "started_at": now, "next_retry_at": None},
                        synchronize_session=False,
                    )
                )
                db.commit()

                if not claimed:
                    return {"_race": True}

                return {
                    "id": task_id,
                    "task_type": task_type,
                    "payload": payload_raw,
                    "timeout_seconds": timeout_seconds,
                }
            finally:
                db.close()

        return await asyncio.to_thread(_claim)

    async def recover_stuck_tasks(self):
        """
        Reset tasks abandoned by a crashed/restarted worker.

        Anything left in "running" past its timeout, or legacy "retrying" tasks
        without a scheduled next_retry_at, goes back to "pending".
        """
        def _recover():
            db = SessionLocal()
            try:
                now = datetime.utcnow()
                stuck = (
                    db.query(models.QueueTask)
                    .filter(models.QueueTask.status.in_(["running", "retrying"]))
                    .all()
                )
                recovered = 0
                for task in stuck:
                    if task.status == "retrying":
                        if task.next_retry_at is None or task.next_retry_at <= now:
                            task.status = "pending"
                            task.started_at = None
                            task.next_retry_at = None
                            recovered += 1
                        continue

                    if task.started_at is None:
                        continue

                    deadline = task.started_at + timedelta(seconds=task.timeout_seconds or 300)
                    if now > deadline:
                        task.status = "pending"
                        task.started_at = None
                        recovered += 1

                if recovered:
                    db.commit()
                    print(f"[QUEUE] Recovered {recovered} abandoned task(s)")
            finally:
                db.close()

        await asyncio.to_thread(_recover)

    async def process_pending_tasks(self):
        """
        Worker loop: continuously claim and process pending tasks from database.
        Uses asyncio.to_thread for DB I/O and wakes immediately on enqueue_task.
        """
        print(f"[QUEUE] Worker started (processing pending tasks)")
        wake_event = self._get_wake_event()

        while True:
            try:
                claimed = await self._claim_next_task()
                if claimed and claimed.get("_race"):
                    # Lost a claim race; retry immediately without sleeping POLL_INTERVAL_SECONDS
                    continue
                if not claimed:
                    if wake_event is not None:
                        wake_event.clear()
                        try:
                            await asyncio.wait_for(wake_event.wait(), timeout=POLL_INTERVAL_SECONDS)
                        except asyncio.TimeoutError:
                            pass
                    else:
                        await asyncio.sleep(POLL_INTERVAL_SECONDS)
                    continue

                task_id = claimed["id"]
                task_type = claimed["task_type"]
                timeout_seconds = claimed["timeout_seconds"]

                print(f"[QUEUE] Processing task {task_id} (type: {task_type})")

                # Deserialize payload
                try:
                    payload = json.loads(claimed["payload"])
                except json.JSONDecodeError:
                    await self._handle_task_failure(
                        task_id,
                        "Invalid JSON payload",
                        "JSONDecodeError",
                        retryable=False,
                    )
                    continue

                # Route to appropriate handler
                if task_type == "workflow_run":
                    await self._execute_task(
                        task_id,
                        timeout_seconds,
                        self._handle_workflow_run,
                        payload,
                    )
                elif task_type == "document_embed":
                    await self._execute_task(
                        task_id,
                        timeout_seconds,
                        self._handle_document_embed,
                        payload,
                    )
                else:
                    await self._handle_task_failure(
                        task_id,
                        f"Unknown task type: {task_type}",
                        "UnknownTaskType",
                        retryable=False,
                    )

            except Exception as e:
                print(f"[QUEUE] Worker error: {e}")
                await asyncio.sleep(1)
    
    async def _handle_workflow_run(self, payload: Dict[str, Any]):
        """Execute a WorkflowRun through WorkflowExecutionEngine."""
        workflow_run_id = payload.get("workflow_run_id")
        if workflow_run_id is None:
            raise ValueError("workflow_run payload requires 'workflow_run_id'")

        from workflow_engine import WorkflowExecutionEngine

        with get_db_context() as db:
            engine = WorkflowExecutionEngine(db, workflow_run_id)
            await engine.execute()
            run = db.query(models.WorkflowRun).filter(
                models.WorkflowRun.id == workflow_run_id
            ).first()
            if run and run.status == "failed":
                if engine.permanent_failure:
                    raise NonRetryableTaskError(f"Workflow run {workflow_run_id} failed permanently")
                raise RuntimeError(f"Workflow run {workflow_run_id} failed")
            return {
                "workflow_run_id": workflow_run_id,
                "status": run.status if run else "unknown",
            }
    
    async def _handle_document_embed(self, payload: Dict[str, Any]):
        """Extract, chunk and embed an uploaded document."""
        document_id = payload.get("document_id")
        file_path = payload.get("file_path")

        if document_id is None or not file_path:
            raise ValueError("document_embed payload requires 'document_id' and 'file_path'")

        # Imported lazily: routes.files imports task_queue, so a module-level
        # import here would create a circular dependency.
        from routes.files import process_file_in_background

        # process_file_in_background is blocking (file I/O + embeddings),
        # so run it in a worker thread instead of blocking the event loop.
        await asyncio.to_thread(
            process_file_in_background,
            SessionLocal,
            document_id,
            file_path,
        )
        return {"document_id": document_id, "embedding_status": "completed"}


# Global queue instance and worker task registry
_queue: Optional[PersistentTaskQueue] = None
_worker_tasks: list[asyncio.Task] = []


async def get_queue() -> PersistentTaskQueue:
    """Get or create the global queue instance."""
    global _queue
    if _queue is None:
        _queue = PersistentTaskQueue()
    return _queue


async def enqueue_task(
    task_type: str,
    payload: Dict[str, Any],
    max_retries: int = 3,
    timeout_seconds: int = 300,
    webhook_url: Optional[str] = None,
    workflow_run_id: Optional[int] = None,
    document_id: Optional[int] = None,
    organization_id: Optional[int] = None,
    created_by: Optional[int] = None,
) -> int:
    """
    Enqueue a task. Returns task_id for monitoring.
    
    Args:
        task_type: Type of task (e.g., "workflow_run", "document_embed")
        payload: Task data as dict
        max_retries: Maximum number of retries on failure
        timeout_seconds: Task timeout in seconds
        webhook_url: Optional webhook URL for progress/completion notifications
        workflow_run_id: Associated workflow run ID
        document_id: Associated document ID
        organization_id: Owning organization ID for tenant isolation
        created_by: User ID that enqueued the task
    
    Returns:
        task_id: Unique task identifier
    """
    queue = await get_queue()
    return await queue.enqueue_task(
        task_type=task_type,
        payload=payload,
        max_retries=max_retries,
        timeout_seconds=timeout_seconds,
        webhook_url=webhook_url,
        workflow_run_id=workflow_run_id,
        document_id=document_id,
        organization_id=organization_id,
        created_by=created_by,
    )


async def start_queue_workers():
    """Start the persistent task queue worker processes."""
    print(f"[QUEUE] Starting {WORKER_COUNT} workers...")
    queue = await get_queue()

    # Requeue anything a previous process left behind before accepting new work.
    await queue.recover_stuck_tasks()

    # Start worker tasks
    _worker_tasks.clear()
    for i in range(WORKER_COUNT):
        task = asyncio.create_task(queue.process_pending_tasks())
        _worker_tasks.append(task)
    
    print(f"[QUEUE] {WORKER_COUNT} workers started")


async def stop_queue_workers():
    """Cancel queue worker tasks cleanly on application shutdown."""
    for task in _worker_tasks:
        if not task.done():
            task.cancel()
    if _worker_tasks:
        await asyncio.gather(*_worker_tasks, return_exceptions=True)
    _worker_tasks.clear()
    if _queue is not None and _queue.http_client is not None and not _queue.http_client.is_closed:
        await _queue.http_client.aclose()


async def get_task_status(task_id: int) -> Optional[Dict[str, Any]]:
    """Query task status and progress."""
    def _query() -> Optional[Dict[str, Any]]:
        db = SessionLocal()
        try:
            task = db.query(models.QueueTask).filter(models.QueueTask.id == task_id).first()
            if not task:
                return None
            return {
                "id": task.id,
                "task_type": task.task_type,
                "status": task.status,
                "progress_percent": task.progress_percent,
                "progress_message": task.progress_message,
                "retry_count": task.retry_count,
                "max_retries": task.max_retries,
                "created_at": task.created_at.isoformat() if task.created_at else None,
                "started_at": task.started_at.isoformat() if task.started_at else None,
                "completed_at": task.completed_at.isoformat() if task.completed_at else None,
                "error_message": task.error_message,
                "result": json.loads(task.result) if task.result else None,
            }
        finally:
            db.close()

    return await asyncio.to_thread(_query)


async def get_dead_letter_tasks(limit: int = 50, organization_id: Optional[int] = None) -> list:
    """Query dead-letter queue tasks, optionally scoped to an organization."""
    def _query() -> list:
        db = SessionLocal()
        try:
            query = db.query(models.QueueTask).filter(models.QueueTask.status == "dead_letter")
            if organization_id is not None:
                query = query.filter(models.QueueTask.organization_id == organization_id)
            tasks = (
                query
                .order_by(models.QueueTask.completed_at.desc())
                .limit(limit)
                .all()
            )
            return [
                {
                    "id": t.id,
                    "task_type": t.task_type,
                    "organization_id": t.organization_id,
                    "error_message": t.error_message,
                    "completed_at": t.completed_at.isoformat() if t.completed_at else None,
                    "retry_count": t.retry_count,
                }
                for t in tasks
            ]
        finally:
            db.close()

    return await asyncio.to_thread(_query)
