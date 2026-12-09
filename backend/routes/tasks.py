"""
Task Queue Monitoring Routes
Provides authenticated, org-scoped endpoints for querying task status, progress, and dead-letter queue.
"""

import json
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session
from typing import Optional

from database import get_db
import models
import auth
import iam
import task_queue

router = APIRouter(prefix="/tasks", tags=["tasks"])


@router.get("")
@router.get("/", include_in_schema=False)
def list_tasks(
    status: Optional[str] = Query(None, description="Filter by status"),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(iam.PermissionChecker(iam.ResourceType.QUEUE_TASK, iam.Action.READ)),
):
    """
    List tasks with optional filtering, scoped to the caller's organization (unless Super Admin).
    """
    query = db.query(models.QueueTask)
    if current_user.role != auth.ROLE_SUPER_ADMIN:
        query = query.filter(models.QueueTask.organization_id == current_user.organization_id)

    if status:
        query = query.filter(models.QueueTask.status == status)

    total = query.count()
    tasks = query.order_by(models.QueueTask.created_at.desc()).offset(offset).limit(limit).all()

    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "tasks": [
            {
                "id": t.id,
                "task_type": t.task_type,
                "status": t.status,
                "organization_id": t.organization_id,
                "progress_percent": t.progress_percent,
                "created_at": t.created_at.isoformat() if t.created_at else None,
                "started_at": t.started_at.isoformat() if t.started_at else None,
                "retry_count": t.retry_count,
            }
            for t in tasks
        ],
    }


@router.get("/dead-letter/queue")
async def list_dead_letter_tasks(
    limit: int = Query(50, ge=1, le=500),
    current_user: models.User = Depends(auth.require_admin),
):
    """
    Get tasks that have exhausted retries and moved to dead-letter queue.
    Org Admins see only their organization's tasks; Super Admins see all.
    """
    org_filter = None if current_user.role == auth.ROLE_SUPER_ADMIN else current_user.organization_id
    dead_letter = await task_queue.get_dead_letter_tasks(limit, organization_id=org_filter)
    return {
        "count": len(dead_letter),
        "limit": limit,
        "tasks": dead_letter,
    }


@router.get("/stats/queue")
def get_queue_stats(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(iam.PermissionChecker(iam.ResourceType.QUEUE_TASK, iam.Action.READ)),
):
    """
    Get queue statistics and health metrics scoped to the caller's organization (unless Super Admin).
    """
    base_query = db.query(models.QueueTask)
    if current_user.role != auth.ROLE_SUPER_ADMIN:
        base_query = base_query.filter(models.QueueTask.organization_id == current_user.organization_id)

    stats = {
        "pending": base_query.filter(models.QueueTask.status == "pending").count(),
        "running": base_query.filter(models.QueueTask.status == "running").count(),
        "completed": base_query.filter(models.QueueTask.status == "completed").count(),
        "failed": base_query.filter(models.QueueTask.status == "failed").count(),
        "dead_letter": base_query.filter(models.QueueTask.status == "dead_letter").count(),
    }

    # Cross-database (SQLite + Postgres) completion-duration calculation
    completed_rows = (
        base_query.with_entities(models.QueueTask.started_at, models.QueueTask.completed_at)
        .filter(
            models.QueueTask.status == "completed",
            models.QueueTask.started_at.isnot(None),
            models.QueueTask.completed_at.isnot(None),
        )
        .order_by(models.QueueTask.completed_at.desc())
        .limit(500)
        .all()
    )
    if completed_rows:
        durations = [(c - s).total_seconds() for s, c in completed_rows if c >= s]
        stats["avg_completion_time_sec"] = sum(durations) / len(durations) if durations else 0.0
    else:
        stats["avg_completion_time_sec"] = 0.0

    return stats


@router.get("/{task_id}")
def get_task(
    task_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(iam.PermissionChecker(iam.ResourceType.QUEUE_TASK, iam.Action.READ)),
):
    """Get detailed status and progress of a task."""
    task = db.query(models.QueueTask).filter(models.QueueTask.id == task_id).first()
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    iam.ensure_org_access(current_user, task.organization_id)

    return {
        "id": task.id,
        "task_type": task.task_type,
        "status": task.status,
        "organization_id": task.organization_id,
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


@router.post("/{task_id}/retry")
def retry_dead_letter_task(
    request: Request,
    task_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.require_admin),
):
    """
    Manually retry a dead-letter task by resetting it to pending status.
    Only admins within the task's organization (or Super Admin) may retry.
    """
    task = db.query(models.QueueTask).filter(models.QueueTask.id == task_id).first()

    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    iam.ensure_org_access(current_user, task.organization_id)

    if task.status != "dead_letter":
        raise HTTPException(
            status_code=400,
            detail=f"Only dead-letter tasks can be retried. Current status: {task.status}",
        )

    # Reset for retry
    task.status = "pending"
    task.retry_count = 0
    task.error_message = None
    task.error_traceback = None
    task.started_at = None
    task.completed_at = None
    db.commit()
    iam.log_audit_sync(db, current_user, "queue_task:retry", "queue_task", task_id, request=request)

    return {
        "task_id": task_id,
        "status": "pending",
        "message": "Task reset to pending queue for retry",
    }
