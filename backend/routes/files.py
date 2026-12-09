import os
from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile, File, Query
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from pydantic import BaseModel, ConfigDict
from typing import List
import datetime

from database import get_db
import models
import auth
import iam
import vector_store
import task_queue

router = APIRouter(prefix="/files", tags=["files"])

# Local directory to store uploaded files (anchored to backend/ by default)
_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UPLOAD_DIR = os.getenv("UPLOAD_DIR") or os.path.join(_BACKEND_DIR, "uploaded_files")
os.makedirs(UPLOAD_DIR, exist_ok=True)
MAX_UPLOAD_BYTES = int(os.getenv("MAX_UPLOAD_BYTES", str(25 * 1024 * 1024)))  # 25 MB default


class DocumentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    owner_id: int
    organization_id: int | None = None
    file_name: str
    file_type: str
    embedding_status: str
    error_message: str | None = None
    created_at: datetime.datetime

_TEXT_EXTENSIONS = {".txt", ".md", ".json", ".csv", ".log", ".yaml", ".yml", ".xml"}


def extract_text_from_file(file_path: str) -> str:
    """Extract plain text from supported document formats; fail loudly otherwise."""
    _, ext = os.path.splitext(file_path)
    ext = ext.lower()

    if ext in _TEXT_EXTENSIONS:
        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            text = f.read()
        if not text.strip():
            raise ValueError("Uploaded text file is empty.")
        return text

    if ext == ".pdf":
        try:
            import pypdf
        except ImportError as exc:
            raise RuntimeError(
                "PDF extraction requires 'pypdf'. Install pypdf in the backend environment."
            ) from exc

        reader = pypdf.PdfReader(file_path)
        pages_text = [(page.extract_text() or "").strip() for page in reader.pages]
        text = "\n\n".join(p for p in pages_text if p)
        if not text.strip():
            raise ValueError("No extractable text found in PDF document.")
        return text

    raise ValueError(
        f"Unsupported file type '{ext or 'unknown'}'. Supported formats: {', '.join(sorted(_TEXT_EXTENSIONS | {'.pdf'}))}"
    )


def process_file_in_background(db_session_factory, document_id: int, file_path: str):
    """
    Background worker task to extract text, chunk it, generate embeddings,
    and index chunks in the local vector store.
    """
    # Need to open a new DB session for background thread
    db = db_session_factory()
    try:
        doc = db.query(models.Document).filter(models.Document.id == document_id).first()
        if not doc:
            return
            
        doc.embedding_status = "processing"
        doc.error_message = None
        db.commit()

        # 1. Text extraction (reuse stored text on retry if disk file is gone)
        if not os.path.exists(file_path) and doc.content and doc.content.strip():
            text = doc.content
        else:
            try:
                text = extract_text_from_file(file_path)
            except (ValueError, RuntimeError, OSError) as exc:
                raise task_queue.NonRetryableTaskError(str(exc)) from exc
            doc.content = text
            db.commit()

        # 2. Chunking (Simple character-based chunking with overlap)
        chunk_size = 1000
        overlap = 200
        chunks = []
        
        if len(text) <= chunk_size:
            chunks.append(text)
        else:
            start = 0
            while start < len(text):
                end = start + chunk_size
                chunks.append(text[start:end])
                start += chunk_size - overlap

        # 3. Check document still exists before indexing (guards concurrent delete)
        org_id = doc.organization_id
        owner_id = doc.owner_id
        file_name = doc.file_name
        still_exists = db.query(models.Document.id).filter(models.Document.id == document_id).first()
        if not still_exists:
            print(f"[FILES] Document {document_id} deleted before indexing; skipping.")
            return

        # 4. Batch embeddings & single commit
        try:
            vector_store.store_chunks_batch(db, document_id, chunks, organization_id=org_id)
        except IntegrityError:
            db.rollback()
            if not db.query(models.Document.id).filter(models.Document.id == document_id).first():
                vector_store.rebuild_org_faiss_index(db, org_id)
                return
            raise

        doc = db.query(models.Document).filter(models.Document.id == document_id).first()
        if not doc:
            vector_store.rebuild_org_faiss_index(db, org_id)
            return

        doc.embedding_status = "completed"
        db.commit()
        print(f"Indexed document {file_name} with {len(chunks)} chunks.")
        try:
            from routes.notifications import create_notification_sync
            create_notification_sync(db, owner_id, f"Document '{file_name}' indexed ({len(chunks)} chunks).")
        except Exception:
            pass
    except Exception as e:
        print(f"Error processing document {document_id}: {str(e)}")
        db.rollback()
        doc = db.query(models.Document).filter(models.Document.id == document_id).first()
        if doc:
            doc.embedding_status = "failed"
            doc.error_message = str(e)[:500]
            db.commit()
            try:
                from routes.notifications import create_notification_sync
                create_notification_sync(db, doc.owner_id, f"Document '{doc.file_name}' indexing failed.")
            except Exception:
                pass
        raise
    finally:
        db.close()

@router.post("/upload", response_model=DocumentResponse)
async def upload_file(
    request: Request,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(iam.PermissionChecker(iam.ResourceType.DOCUMENT, iam.Action.CREATE))
):
    raw_name = os.path.basename(file.filename or "upload.bin")
    safe_filename = "".join([c if c.isalnum() or c in [".", "-", "_"] else "_" for c in raw_name]) or "upload.bin"
    file_path = os.path.join(UPLOAD_DIR, f"{datetime.datetime.utcnow().timestamp()}_{safe_filename}")

    total_bytes = 0
    try:
        with open(file_path, "wb") as buffer:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"File exceeds maximum allowed size of {MAX_UPLOAD_BYTES} bytes.",
                    )
                buffer.write(chunk)
    except Exception:
        if os.path.exists(file_path):
            os.remove(file_path)
        raise

    # Save Document record scoped to the user's organization
    doc = models.Document(
        owner_id=current_user.id,
        organization_id=current_user.organization_id,
        file_name=raw_name,
        file_path=file_path,
        file_type=file.content_type or "application/octet-stream",
        embedding_status="pending"
    )
    db.add(doc)
    db.commit()
    db.refresh(doc)
    iam.log_audit_sync(db, current_user, "document:create", "document", doc.id, request=request)

    # Enqueue background file processing on the persistent task queue
    try:
        await task_queue.enqueue_task(
            "document_embed",
            {"document_id": doc.id, "file_path": file_path},
            document_id=doc.id,
            organization_id=current_user.organization_id,
            created_by=current_user.id,
        )
    except Exception:
        db.delete(doc)
        db.commit()
        if os.path.exists(file_path):
            try:
                os.remove(file_path)
            except OSError:
                pass
        raise

    return doc

@router.get("", response_model=List[DocumentResponse])
def list_files(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(iam.PermissionChecker(iam.ResourceType.DOCUMENT, iam.Action.READ)),
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
):
    return (
        db.query(models.Document)
        .filter(models.Document.organization_id == current_user.organization_id)
        .order_by(models.Document.created_at.desc())
        .offset(skip)
        .limit(limit)
        .all()
    )

@router.get("/{document_id}", response_model=DocumentResponse)
def get_document(
    document_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(iam.PermissionChecker(iam.ResourceType.DOCUMENT, iam.Action.READ, "document_id"))
):
    doc = db.query(models.Document).filter(models.Document.id == document_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found.")
    iam.ensure_org_access(current_user, doc.organization_id)
    return doc


@router.post("/{document_id}/retry", response_model=DocumentResponse)
async def retry_document(
    request: Request,
    document_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(iam.PermissionChecker(iam.ResourceType.DOCUMENT, iam.Action.CREATE, "document_id")),
):
    doc = db.query(models.Document).filter(models.Document.id == document_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found.")
    iam.ensure_org_access(current_user, doc.organization_id)

    if not os.path.exists(doc.file_path) and not (doc.content and doc.content.strip()):
        raise HTTPException(
            status_code=400,
            detail="Original uploaded file is no longer on disk; please re-upload the document.",
        )

    doc.embedding_status = "pending"
    doc.error_message = None
    db.commit()
    db.refresh(doc)

    await task_queue.enqueue_task(
        "document_embed",
        {"document_id": doc.id, "file_path": doc.file_path},
        document_id=doc.id,
        organization_id=doc.organization_id,
        created_by=current_user.id,
    )
    iam.log_audit_sync(db, current_user, "document:retry", "document", doc.id, request=request)
    return doc


@router.delete("/{document_id}")
def delete_document(
    request: Request,
    document_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(iam.PermissionChecker(iam.ResourceType.DOCUMENT, iam.Action.DELETE, "document_id")),
):
    doc = db.query(models.Document).filter(models.Document.id == document_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found.")
    iam.ensure_org_access(current_user, doc.organization_id)

    org_id = doc.organization_id
    file_path = doc.file_path
    db.delete(doc)
    db.commit()

    if file_path and os.path.exists(file_path):
        try:
            os.remove(file_path)
        except OSError as exc:
            print(f"Warning: could not remove file {file_path}: {exc}")

    vector_store.rebuild_org_faiss_index(db, org_id)
    iam.log_audit_sync(db, current_user, "document:delete", "document", document_id, request=request)
    return {"message": "Document deleted successfully."}
