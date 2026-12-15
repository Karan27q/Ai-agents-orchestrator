"""
IAM Routes - Role and Permission Management
"""

from fastapi import APIRouter, Depends, HTTPException, Request, status, Query
from sqlalchemy.orm import Session
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from typing import List, Optional
from datetime import datetime, timedelta

from database import get_db
import models
import auth
import iam
import mailer
from rate_limiter import limiter

router = APIRouter(prefix="/iam", tags=["iam"])


# ============================================================================
# Pydantic Models for Request/Response
# ============================================================================

class PermissionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    resource: str
    action: str
    description: Optional[str]


class RoleResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    description: Optional[str]
    permissions: List[PermissionResponse]


class RoleAssignRequest(BaseModel):
    user_id: int
    role: str  # one of auth.ALL_ROLES


class OrgUserCreateRequest(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=8, max_length=128)
    role: str = auth.ROLE_VIEWER


class OrgUserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    email: str
    role: str
    organization_id: int
    email_verified: bool
    created_at: datetime


class ResourcePermissionRequest(BaseModel):
    user_id: int
    resource_type: str  # "workflow", "document", "organization"
    resource_id: int
    permission: str  # "read", "write", "delete", "share"
    expires_in_days: Optional[int] = None  # Optional expiration


class ResourcePermissionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    user_id: int
    resource_type: str
    resource_id: int
    permission: str
    granted_by: Optional[int]
    granted_at: datetime
    expires_at: Optional[datetime]


class UserPermissionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    user_id: int
    email: str
    role: str
    permissions: List[str]  # e.g., ["workflow:create", "workflow:read", ...]
    resource_permissions: List[ResourcePermissionResponse]


class AuditLogResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    user_id: Optional[int]
    action: str
    resource_type: Optional[str]
    resource_id: Optional[int]
    status: str
    details: Optional[str]
    ip_address: Optional[str]
    created_at: datetime


# ============================================================================
# Organization User Onboarding & Permission Management Endpoints
# ============================================================================

@router.get("/users", response_model=List[OrgUserResponse])
def list_org_users(
    current_user: models.User = Depends(iam.PermissionChecker(iam.ResourceType.USER, iam.Action.READ)),
    db: Session = Depends(get_db),
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
):
    """List users within the caller's organization (or all organizations for Super Admin)."""
    query = db.query(models.User)
    if current_user.role != auth.ROLE_SUPER_ADMIN:
        query = query.filter(models.User.organization_id == current_user.organization_id)
    return query.order_by(models.User.created_at.asc()).offset(skip).limit(limit).all()


@router.post("/users", response_model=OrgUserResponse)
@limiter.limit("20/minute")
def create_org_user(
    request: Request,
    req: OrgUserCreateRequest,
    current_user: models.User = Depends(iam.PermissionChecker(iam.ResourceType.USER, iam.Action.CREATE)),
    db: Session = Depends(get_db),
):
    """Create and onboard a new user into the caller's organization."""
    if req.role not in auth.ALL_ROLES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid role. Must be one of: {', '.join(auth.ALL_ROLES)}",
        )
    if req.role == auth.ROLE_SUPER_ADMIN and current_user.role != auth.ROLE_SUPER_ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only a Super Admin can create a Super Admin user",
        )

    existing = db.query(models.User).filter(models.User.email == req.email).first()
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A user with this email is already registered.",
        )

    new_user = models.User(
        email=req.email,
        password_hash=auth.get_password_hash(req.password),
        role=req.role,
        organization_id=current_user.organization_id,
        email_verified=False,
    )
    db.add(new_user)
    db.flush()
    verification_token = auth.create_email_verification_token(db, new_user.id, commit=False)
    db.commit()
    db.refresh(new_user)

    mailer.send_verification_email(new_user.email, verification_token.token, user_id=new_user.id)
    iam.log_audit_sync(
        db,
        current_user,
        "user:create",
        "user",
        new_user.id,
        details={"email": new_user.email, "role": new_user.role},
        request=request,
    )
    return new_user


@router.get("/users/{user_id}/permissions", response_model=UserPermissionResponse)
def get_user_permissions(
    user_id: int,
    current_user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    """
    Get all permissions for a user (role-based + resource-specific).
    Only Admin (within their org, or Super Admin globally) or the user themselves can view this.
    """
    if not auth.is_admin(current_user) and current_user.id != user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only view your own permissions",
        )
    
    user = db.query(models.User).filter(models.User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    iam.ensure_org_access(current_user, user.organization_id)
    
    permissions = iam.get_user_role_permissions(db, user)
    resource_permissions = db.query(models.ResourcePermission).filter(
        models.ResourcePermission.user_id == user_id
    ).all()
    
    return {
        "user_id": user.id,
        "email": user.email,
        "role": user.role,
        "permissions": permissions,
        "resource_permissions": resource_permissions,
    }


@router.post("/users/{user_id}/role", response_model=dict)
@limiter.limit("10/minute")
def assign_user_role(
    request: Request,
    user_id: int,
    req: RoleAssignRequest,
    current_user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    """
    Assign a role to a user. Only Admin can do this within their organization.
    """
    if not auth.is_admin(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only administrators can assign roles",
        )
    
    user = db.query(models.User).filter(models.User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    iam.ensure_org_access(current_user, user.organization_id)

    # Prevent Org Admin from modifying a Super Admin
    if user.role == auth.ROLE_SUPER_ADMIN and current_user.role != auth.ROLE_SUPER_ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only a Super Admin can modify another Super Admin",
        )
    
    # Validate role
    valid_roles = list(auth.ALL_ROLES)
    if req.role not in valid_roles:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid role. Must be one of: {', '.join(valid_roles)}",
        )

    # Only a Super Admin may mint another Super Admin.
    if req.role == auth.ROLE_SUPER_ADMIN and current_user.role != auth.ROLE_SUPER_ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only a Super Admin can assign the Super Admin role",
        )

    old_role = user.role
    user.role = req.role
    db.commit()
    auth.UserCache.invalidate(user.email)
    
    # Log audit
    iam.log_audit_sync(
        db,
        current_user,
        "user:role_assign",
        "user",
        user_id,
        details={"old_role": old_role, "new_role": req.role},
        request=request,
    )
    
    return {"message": f"User role updated to {req.role}", "user_id": user_id}


# ============================================================================
# Resource-Level Permission Management
# ============================================================================

_ALLOWED_RESOURCE_TYPES = {"workflow", "document", "organization"}
_ALLOWED_RESOURCE_PERMS = {"read", "write", "create", "update", "delete", "execute", "share"}


def _get_resource_org_id(db: Session, resource_type: str, resource_id: int) -> Optional[int]:
    if resource_type == "workflow":
        wf = db.query(models.Workflow).filter(models.Workflow.id == resource_id).first()
        return wf.organization_id if wf else None
    if resource_type == "document":
        doc = db.query(models.Document).filter(models.Document.id == resource_id).first()
        return doc.organization_id if doc else None
    if resource_type == "organization":
        org = db.query(models.Organization).filter(models.Organization.id == resource_id).first()
        return org.id if org else None
    return None


@router.post("/permissions/resource", response_model=ResourcePermissionResponse)
@limiter.limit("20/minute")
def grant_resource_permission(
    request: Request,
    req: ResourcePermissionRequest,
    current_user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    """
    Grant a user specific permission on a resource within the same organization.
    Only Admin can grant permissions.
    """
    if not auth.is_admin(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only administrators can grant resource permissions",
        )

    if req.resource_type not in _ALLOWED_RESOURCE_TYPES:
        raise HTTPException(status_code=400, detail="Invalid resource_type")
    if req.permission not in _ALLOWED_RESOURCE_PERMS:
        raise HTTPException(status_code=400, detail="Invalid permission")
    if req.expires_in_days is not None and req.expires_in_days <= 0:
        raise HTTPException(status_code=400, detail="expires_in_days must be positive")
    
    # Validate target user exists and is in the caller's org
    target_user = db.query(models.User).filter(models.User.id == req.user_id).first()
    if not target_user:
        raise HTTPException(status_code=404, detail="Target user not found")
    iam.ensure_org_access(current_user, target_user.organization_id)

    # Validate target resource exists and belongs to the same organization
    resource_org_id = _get_resource_org_id(db, req.resource_type, req.resource_id)
    if resource_org_id is None:
        raise HTTPException(status_code=404, detail="Target resource not found")
    iam.ensure_org_access(current_user, resource_org_id)
    if target_user.organization_id != resource_org_id and current_user.role != auth.ROLE_SUPER_ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot grant permissions across organizations",
        )
    
    # Check if permission already exists
    existing = db.query(models.ResourcePermission).filter(
        models.ResourcePermission.user_id == req.user_id,
        models.ResourcePermission.resource_type == req.resource_type,
        models.ResourcePermission.resource_id == req.resource_id,
        models.ResourcePermission.permission == req.permission,
    ).first()
    
    if existing:
        raise HTTPException(
            status_code=400,
            detail="Permission already exists for this user/resource combination",
        )
    
    # Create permission
    expires_at = None
    if req.expires_in_days:
        expires_at = datetime.utcnow() + timedelta(days=req.expires_in_days)
    
    permission = models.ResourcePermission(
        user_id=req.user_id,
        resource_type=req.resource_type,
        resource_id=req.resource_id,
        permission=req.permission,
        granted_by=current_user.id,
        expires_at=expires_at,
    )
    db.add(permission)
    db.commit()
    db.refresh(permission)
    
    # Log audit
    iam.log_audit_sync(
        db,
        current_user,
        "permission:grant",
        req.resource_type,
        req.resource_id,
        details={
            "user_id": req.user_id,
            "permission": req.permission,
            "expires_at": expires_at.isoformat() if expires_at else None,
        },
        request=request,
    )
    
    return permission


@router.delete("/permissions/resource/{permission_id}")
@limiter.limit("20/minute")
def revoke_resource_permission(
    request: Request,
    permission_id: int,
    current_user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    """
    Revoke a resource permission. Only Admin within the same org can do this.
    """
    if not auth.is_admin(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only administrators can revoke permissions",
        )
    
    permission = db.query(models.ResourcePermission).filter(
        models.ResourcePermission.id == permission_id
    ).first()
    
    if not permission:
        raise HTTPException(status_code=404, detail="Permission not found")

    target_user = db.query(models.User).filter(models.User.id == permission.user_id).first()
    if target_user:
        iam.ensure_org_access(current_user, target_user.organization_id)
    
    # Log audit before deletion
    iam.log_audit_sync(
        db,
        current_user,
        "permission:revoke",
        permission.resource_type,
        permission.resource_id,
        details={"user_id": permission.user_id, "permission": permission.permission},
        request=request,
    )
    
    db.delete(permission)
    db.commit()
    
    return {"message": "Permission revoked successfully"}


@router.get("/permissions/resource", response_model=List[ResourcePermissionResponse])
def list_resource_permissions(
    resource_type: Optional[str] = Query(None),
    resource_id: Optional[int] = Query(None),
    user_id: Optional[int] = Query(None),
    current_user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    """
    List resource permissions with optional filtering.
    Super Admin sees all; Org Admin sees their org; others see only their own.
    """
    query = db.query(models.ResourcePermission)

    if current_user.role == auth.ROLE_SUPER_ADMIN:
        pass
    elif auth.is_admin(current_user):
        query = query.join(models.User, models.ResourcePermission.user_id == models.User.id).filter(
            models.User.organization_id == current_user.organization_id
        )
    else:
        query = query.filter(models.ResourcePermission.user_id == current_user.id)
    
    if resource_type:
        query = query.filter(models.ResourcePermission.resource_type == resource_type)
    if resource_id:
        query = query.filter(models.ResourcePermission.resource_id == resource_id)
    if user_id:
        query = query.filter(models.ResourcePermission.user_id == user_id)
    
    return query.all()


# ============================================================================
# Audit Log Endpoints
# ============================================================================

@router.get("/audit-logs", response_model=List[AuditLogResponse])
def list_audit_logs(
    action: Optional[str] = Query(None),
    user_id: Optional[int] = Query(None),
    resource_type: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    current_user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    """
    List audit logs with optional filtering.
    Super Admin sees all logs; Org Admin sees logs for users in their organization.
    """
    if not auth.is_admin(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only administrators can view audit logs",
        )
    
    query = db.query(models.AuditLog)
    if current_user.role != auth.ROLE_SUPER_ADMIN:
        query = query.join(models.User, models.AuditLog.user_id == models.User.id).filter(
            models.User.organization_id == current_user.organization_id
        )
    
    if action:
        query = query.filter(models.AuditLog.action == action)
    if user_id:
        query = query.filter(models.AuditLog.user_id == user_id)
    if resource_type:
        query = query.filter(models.AuditLog.resource_type == resource_type)
    
    logs = query.order_by(models.AuditLog.created_at.desc()).offset(offset).limit(limit).all()
    
    return logs


@router.get("/audit-logs/stats", response_model=dict)
def get_audit_stats(
    current_user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    """
    Get audit statistics scoped to the caller's organization (or global for Super Admin).
    """
    if not auth.is_admin(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only administrators can view audit statistics",
        )
    
    base_query = db.query(models.AuditLog)
    if current_user.role != auth.ROLE_SUPER_ADMIN:
        base_query = base_query.join(models.User, models.AuditLog.user_id == models.User.id).filter(
            models.User.organization_id == current_user.organization_id
        )

    total_actions = base_query.count()
    failed_actions = base_query.filter(
        models.AuditLog.status == "failure"
    ).count()
    
    return {
        "total_actions": total_actions,
        "failed_actions": failed_actions,
        "success_rate": ((total_actions - failed_actions) / max(total_actions, 1)) * 100,
    }


# ============================================================================
# Role Management Endpoints
# ============================================================================

@router.get("/roles", response_model=List[dict])
async def list_roles(
    current_user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    """
    List all available roles and their permissions (from DB when seeded, else defaults).
    """
    db_roles = db.query(models.Role).order_by(models.Role.id.asc()).all()
    if db_roles:
        return [
            {
                "name": r.name,
                "permissions": [f"{p.resource}:{p.action}" for p in r.permissions],
            }
            for r in db_roles
        ]
    roles_info = []
    for role_name, permissions in iam.DEFAULT_ROLE_PERMISSIONS.items():
        roles_info.append({
            "name": role_name,
            "permissions": [f"{resource}:{action}" for resource, action in permissions],
        })
    return roles_info


@router.get("/permissions", response_model=List[dict])
async def list_all_permissions(
    current_user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    """
    List all available resource:action permission combinations.
    """
    db_perms = db.query(models.Permission).order_by(models.Permission.resource, models.Permission.action).all()
    if db_perms:
        return [{"resource": p.resource, "action": p.action} for p in db_perms]
    all_permissions = set()
    for role_perms in iam.DEFAULT_ROLE_PERMISSIONS.values():
        for resource, action in role_perms:
            all_permissions.add((resource, action))
    
    return [{"resource": r, "action": a} for r, a in sorted(all_permissions)]
