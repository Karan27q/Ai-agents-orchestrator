from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field
from typing import List, Optional, Any

from database import get_db
import models
import auth
import iam
import vector_store
from rate_limiter import limiter

router = APIRouter(prefix="/search", tags=["search"])

class SemanticSearchRequest(BaseModel):
    query: str
    limit: Optional[int] = Field(5, ge=1, le=50)
    document_id: Optional[int] = None

class SearchResultChunk(BaseModel):
    document_id: int
    file_name: str
    chunk_text: str
    similarity: float

class GlobalSearchResponse(BaseModel):
    workflows: List[Any]
    documents: List[Any]
    semantic_chunks: List[SearchResultChunk]

@router.post("/semantic", response_model=List[SearchResultChunk])
@limiter.limit("30/minute")
def search_semantic(
    request: Request,
    req: SemanticSearchRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(iam.PermissionChecker(iam.ResourceType.DOCUMENT, iam.Action.READ))
):
    target_org_id = current_user.organization_id
    if req.document_id is not None:
        doc = db.query(models.Document).filter(models.Document.id == req.document_id).first()
        if not doc:
            raise HTTPException(status_code=404, detail="Document not found.")
        iam.ensure_org_access(current_user, doc.organization_id)
        target_org_id = doc.organization_id

    results = vector_store.search_semantic(
        db,
        req.query,
        limit=req.limit or 5,
        document_id=req.document_id,
        organization_id=target_org_id,
    )
    
    response_data = []
    for chunk, similarity in results:
        response_data.append({
            "document_id": chunk.document_id,
            "file_name": chunk.document.file_name,
            "chunk_text": chunk.chunk_text,
            "similarity": similarity
        })
    return response_data

@router.get("", response_model=GlobalSearchResponse)
def global_search(
    q: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(iam.PermissionChecker(iam.ResourceType.DOCUMENT, iam.Action.READ))
):
    """
    Performs a hybrid global search across workflows, documents (metadata),
    and semantic vector chunks, strictly scoped to the caller's organization.
    """
    if not q or len(q) < 2:
        return {"workflows": [], "documents": [], "semantic_chunks": []}

    # 1. Search Workflows in Org (if caller has workflow:read)
    workflows = []
    if iam.check_permission_sync(current_user, iam.ResourceType.WORKFLOW, iam.Action.READ, db=db):
        workflows = db.query(models.Workflow).filter(
            models.Workflow.organization_id == current_user.organization_id,
            models.Workflow.name.ilike(f"%{q}%")
        ).limit(5).all()

    # 2. Search Documents in Org
    documents = db.query(models.Document).filter(
        models.Document.organization_id == current_user.organization_id,
        models.Document.file_name.ilike(f"%{q}%")
    ).limit(5).all()

    # 3. Search Semantic Chunks in Org
    semantic_results = vector_store.search_semantic(
        db,
        q,
        limit=5,
        organization_id=current_user.organization_id,
    )
    chunks_response = []
    for chunk, similarity in semantic_results:
        chunks_response.append({
            "document_id": chunk.document_id,
            "file_name": chunk.document.file_name,
            "chunk_text": chunk.chunk_text,
            "similarity": similarity
        })

    # Prepare serialized lists
    workflows_list = [
        {"id": w.id, "name": w.name, "description": w.description, "status": w.status}
        for w in workflows
    ]
    documents_list = [
        {"id": d.id, "file_name": d.file_name, "file_type": d.file_type, "status": d.embedding_status}
        for d in documents
    ]

    return {
        "workflows": workflows_list,
        "documents": documents_list,
        "semantic_chunks": chunks_response
    }
