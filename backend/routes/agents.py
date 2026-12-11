import json
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from pydantic import BaseModel, ConfigDict
from typing import List, Optional
import datetime

from database import get_db
import models
import auth
import iam
from agents import ResearchAgentOrchestrator
from rate_limiter import limiter

router = APIRouter(prefix="/agents", tags=["agents"])

class ResearchRequest(BaseModel):
    topic: str

class AgentTaskResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    task_type: str
    payload: str
    status: str
    result: Optional[str]
    created_at: datetime.datetime

@router.post("/research")
@limiter.limit("20/minute")
async def start_research(
    request: Request,
    req: ResearchRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(iam.PermissionChecker(iam.ResourceType.AGENT_TASK, iam.Action.CREATE))
):
    """
    Spawns a Multi-Agent Research flow and streams back events via SSE (Server-Sent Events).
    The flow covers: Planner -> Research -> Critic -> Writer -> Citation agents, followed by token streaming.
    Saves the final report to the DB in agent_tasks.
    """
    orchestrator = ResearchAgentOrchestrator()
    
    # Save a record of the research task scoped to the caller's organization
    task = models.AgentTask(
        task_type="research",
        payload=json.dumps({"topic": req.topic, "user_id": current_user.id}),
        status="running",
        organization_id=current_user.organization_id,
        created_by=current_user.id,
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    iam.log_audit_sync(db, current_user, "agent_task:create", "agent_task", task.id, request=request)

    async def event_generator():
        from database import SessionLocal
        from routes.notifications import create_notification

        final_report = ""
        final_sources = []
        final_status = "completed"
        error_result = None
        try:
            async for event in orchestrator.run_research_flow(
                req.topic,
                organization_id=current_user.organization_id,
                db_session_factory=SessionLocal,
            ):
                if event.get("type") == "sources":
                    final_sources = event.get("sources") or []
                elif event.get("type") == "completed":
                    final_report = event.get("report", "")
                    if event.get("sources"):
                        final_sources = event["sources"]
                yield f"data: {json.dumps(event)}\n\n"
        except Exception as e:
            final_status = "failed"
            error_result = f"Error occurred: {str(e)}"
            yield f"data: {json.dumps({'type': 'error', 'message': str(e)})}\n\n"
        except BaseException:
            final_status = "cancelled"
            error_result = "Stream closed before completion"
            raise
        finally:
            with SessionLocal() as db_session:
                db_task = db_session.query(models.AgentTask).filter(models.AgentTask.id == task.id).first()
                if db_task:
                    db_task.status = final_status
                    db_task.result = final_report if final_status == "completed" else error_result
                    if final_sources:
                        try:
                            payload_data = json.loads(db_task.payload or "{}")
                        except Exception:
                            payload_data = {"topic": req.topic, "user_id": current_user.id}
                        payload_data["sources"] = final_sources
                        db_task.payload = json.dumps(payload_data)
                    db_session.commit()
                if final_status in ("completed", "failed"):
                    try:
                        await create_notification(
                            db_session,
                            current_user.id,
                            f"Research task '{req.topic[:40]}' {final_status}.",
                        )
                    except Exception:
                        pass

    return StreamingResponse(event_generator(), media_type="text/event-stream")

@router.get("/tasks", response_model=List[AgentTaskResponse])
def list_tasks(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(iam.PermissionChecker(iam.ResourceType.AGENT_TASK, iam.Action.READ)),
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
):
    return (
        db.query(models.AgentTask)
        .filter(models.AgentTask.organization_id == current_user.organization_id)
        .order_by(models.AgentTask.created_at.desc())
        .offset(skip)
        .limit(limit)
        .all()
    )
