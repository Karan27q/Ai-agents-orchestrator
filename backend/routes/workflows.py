from fastapi import APIRouter, Depends, HTTPException, Request, status, BackgroundTasks, Query
from sqlalchemy.orm import Session
from pydantic import BaseModel, ConfigDict, field_validator
from typing import List, Optional
import datetime
import json

from database import get_db
import models
import auth
import iam
import task_queue

router = APIRouter(prefix="/workflows", tags=["workflows"])

class WorkflowCreate(BaseModel):
    name: str
    description: Optional[str] = None
    workflow_json: str
    status: Optional[str] = "draft"

    @field_validator("workflow_json")
    @classmethod
    def validate_workflow_json(cls, value: str) -> str:
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"workflow_json must be valid JSON: {exc}") from exc

        if not isinstance(parsed, dict):
            raise ValueError("workflow_json must be a JSON object.")

        nodes = parsed.get("nodes", [])
        edges = parsed.get("edges", [])
        if not isinstance(nodes, list) or not isinstance(edges, list):
            raise ValueError("workflow_json 'nodes' and 'edges' must be arrays.")
        seen_ids = set()
        for node in nodes:
            if not isinstance(node, dict) or not node.get("id"):
                raise ValueError("Each node in workflow_json must be an object with an 'id'.")
            node_id = node["id"]
            if node_id in seen_ids:
                raise ValueError(f"Duplicate node id '{node_id}' in workflow_json.")
            seen_ids.add(node_id)
        for edge in edges:
            if not isinstance(edge, dict) or not edge.get("source") or not edge.get("target"):
                raise ValueError("Each edge in workflow_json must be an object with 'source' and 'target'.")
            if edge["source"] not in seen_ids or edge["target"] not in seen_ids:
                raise ValueError("Each edge 'source' and 'target' must reference an existing node id.")
        return value

class WorkflowResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    description: Optional[str]
    workflow_json: str
    status: str
    organization_id: int
    created_at: datetime.datetime
    updated_at: datetime.datetime

class WorkflowRunResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    workflow_id: int
    status: str
    started_at: datetime.datetime
    completed_at: Optional[datetime.datetime]
    logs: str
    results: Optional[str]

@router.post("", response_model=WorkflowResponse)
def create_workflow(
    request: Request,
    workflow_in: WorkflowCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(iam.PermissionChecker(iam.ResourceType.WORKFLOW, iam.Action.CREATE))
):
    workflow = models.Workflow(
        name=workflow_in.name,
        description=workflow_in.description,
        workflow_json=workflow_in.workflow_json,
        status=workflow_in.status,
        organization_id=current_user.organization_id,
        created_by=current_user.id
    )
    db.add(workflow)
    db.commit()
    db.refresh(workflow)
    iam.log_audit_sync(db, current_user, "workflow:create", "workflow", workflow.id, request=request)
    return workflow

@router.get("", response_model=List[WorkflowResponse])
def list_workflows(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(iam.PermissionChecker(iam.ResourceType.WORKFLOW, iam.Action.READ)),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500)
):
    """List workflows with pagination for better throughput."""
    query = db.query(models.Workflow).filter(
        models.Workflow.organization_id == current_user.organization_id
    )
    
    # Apply pagination
    workflows = query.order_by(models.Workflow.created_at.desc()).offset(skip).limit(limit).all()
    
    return workflows

@router.get("/{workflow_id}", response_model=WorkflowResponse)
def get_workflow(
    workflow_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(iam.PermissionChecker(iam.ResourceType.WORKFLOW, iam.Action.READ, "workflow_id"))
):
    workflow = db.query(models.Workflow).filter(models.Workflow.id == workflow_id).first()
    if not workflow:
        raise HTTPException(status_code=404, detail="Workflow not found.")
    iam.ensure_org_access(current_user, workflow.organization_id)
    return workflow

@router.put("/{workflow_id}", response_model=WorkflowResponse)
def update_workflow(
    request: Request,
    workflow_id: int,
    workflow_in: WorkflowCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(iam.PermissionChecker(iam.ResourceType.WORKFLOW, iam.Action.UPDATE, "workflow_id"))
):
    workflow = db.query(models.Workflow).filter(models.Workflow.id == workflow_id).first()
    if not workflow:
        raise HTTPException(status_code=404, detail="Workflow not found.")
    iam.ensure_org_access(current_user, workflow.organization_id)
        
    workflow.name = workflow_in.name
    workflow.description = workflow_in.description
    workflow.workflow_json = workflow_in.workflow_json
    workflow.status = workflow_in.status
    workflow.updated_at = datetime.datetime.utcnow()
    
    db.commit()
    db.refresh(workflow)
    iam.log_audit_sync(db, current_user, "workflow:update", "workflow", workflow.id, request=request)
    return workflow

@router.delete("/{workflow_id}")
def delete_workflow(
    request: Request,
    workflow_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(iam.PermissionChecker(iam.ResourceType.WORKFLOW, iam.Action.DELETE, "workflow_id"))
):
    workflow = db.query(models.Workflow).filter(models.Workflow.id == workflow_id).first()
    if not workflow:
        raise HTTPException(status_code=404, detail="Workflow not found.")
    iam.ensure_org_access(current_user, workflow.organization_id)
        
    db.delete(workflow)
    db.commit()
    iam.log_audit_sync(db, current_user, "workflow:delete", "workflow", workflow_id, request=request)
    return {"message": "Workflow deleted successfully."}

@router.post("/{workflow_id}/run", response_model=WorkflowRunResponse)
async def run_workflow(
    request: Request,
    workflow_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(iam.PermissionChecker(iam.ResourceType.WORKFLOW, iam.Action.EXECUTE, "workflow_id"))
):
    workflow = db.query(models.Workflow).filter(models.Workflow.id == workflow_id).first()
    if not workflow:
        raise HTTPException(status_code=404, detail="Workflow not found.")
    iam.ensure_org_access(current_user, workflow.organization_id)
        
    # Create workflow run
    run = models.WorkflowRun(
        workflow_id=workflow.id,
        status="pending",
        logs="Initialising workflow run...",
        started_at=datetime.datetime.utcnow()
    )
    db.add(run)
    db.commit()
    db.refresh(run)
    iam.log_audit_sync(db, current_user, "workflow:execute", "workflow", workflow.id, details={"run_id": run.id}, request=request)
    
    # Enqueue execution on the persistent task queue
    await task_queue.enqueue_task(
        "workflow_run",
        {"workflow_run_id": run.id},
        workflow_run_id=run.id,
        organization_id=current_user.organization_id,
        created_by=current_user.id,
    )
    
    return run

@router.get("/{workflow_id}/runs", response_model=List[WorkflowRunResponse])
def list_workflow_runs(
    workflow_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(iam.PermissionChecker(iam.ResourceType.WORKFLOW, iam.Action.READ, "workflow_id"))
):
    workflow = db.query(models.Workflow).filter(models.Workflow.id == workflow_id).first()
    if not workflow:
        raise HTTPException(status_code=404, detail="Workflow not found.")
    iam.ensure_org_access(current_user, workflow.organization_id)
        
    return db.query(models.WorkflowRun).filter(
        models.WorkflowRun.workflow_id == workflow_id
    ).order_by(models.WorkflowRun.started_at.desc()).all()

@router.get("/runs/recent")
def list_recent_runs(
    limit: int = Query(5, ge=1, le=50),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(iam.PermissionChecker(iam.ResourceType.WORKFLOW, iam.Action.READ)),
):
    """Fetch recent workflow runs across the caller's organization in one query."""
    base_query = (
        db.query(models.WorkflowRun)
        .join(models.Workflow, models.WorkflowRun.workflow_id == models.Workflow.id)
        .filter(models.Workflow.organization_id == current_user.organization_id)
    )
    total = base_query.count()
    runs = (
        base_query
        .order_by(models.WorkflowRun.started_at.desc())
        .limit(limit)
        .all()
    )
    return {
        "total": total,
        "runs": [WorkflowRunResponse.model_validate(r) for r in runs],
    }


@router.get("/runs/{run_id}", response_model=WorkflowRunResponse)
def get_run_details(
    run_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    run = db.query(models.WorkflowRun).filter(models.WorkflowRun.id == run_id).first()
    if not run:
        raise HTTPException(status_code=404, detail="Workflow run not found.")
        
    # Verify organization access and workflow read permission (including resource grants)
    iam.ensure_org_access(current_user, run.workflow.organization_id)
    if not iam.check_permission_sync(current_user, iam.ResourceType.WORKFLOW, iam.Action.READ, run.workflow_id, db):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Permission denied: workflow:read")
        
    return run
