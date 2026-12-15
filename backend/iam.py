"""
IAM (Identity & Access Management) - Authorization module
Provides RBAC (Role-Based Access Control) with resource-level permissions.
"""

import json
from enum import Enum
from typing import Optional, List, Callable, Any
from functools import wraps
from datetime import datetime

from fastapi import Depends, HTTPException, status, Request
from sqlalchemy.orm import Session

import models
import auth
from database import get_db


class ResourceType(Enum):
    """Resource types that can be protected."""
    WORKFLOW = "workflow"
    DOCUMENT = "document"
    ORGANIZATION = "organization"
    USER = "user"
    AGENT_TASK = "agent_task"
    QUEUE_TASK = "queue_task"


class Action(Enum):
    """Available actions on resources."""
    CREATE = "create"
    READ = "read"
    UPDATE = "update"
    DELETE = "delete"
    EXECUTE = "execute"
    SHARE = "share"


class Role(Enum):
    """Built-in roles. Names must match auth.ROLE_* exactly."""
    SUPER_ADMIN = auth.ROLE_SUPER_ADMIN
    ORG_ADMIN = auth.ROLE_ORG_ADMIN
    RESEARCH_MANAGER = auth.ROLE_RESEARCH_MANAGER
    WORKFLOW_DEVELOPER = auth.ROLE_WORKFLOW_DEVELOPER
    VIEWER = auth.ROLE_VIEWER


# Default role permissions mapping (keys must match auth.ALL_ROLES)
DEFAULT_ROLE_PERMISSIONS = {
    auth.ROLE_SUPER_ADMIN: [
        ("workflow", "create"),
        ("workflow", "read"),
        ("workflow", "update"),
        ("workflow", "delete"),
        ("workflow", "execute"),
        ("workflow", "share"),
        ("document", "create"),
        ("document", "read"),
        ("document", "update"),
        ("document", "delete"),
        ("document", "share"),
        ("organization", "read"),
        ("organization", "update"),
        ("organization", "delete"),
        ("organization", "share"),
        ("user", "read"),
        ("user", "create"),
        ("user", "update"),
        ("user", "delete"),
        ("agent_task", "create"),
        ("agent_task", "read"),
        ("queue_task", "read"),
        ("queue_task", "update"),
    ],
    auth.ROLE_ORG_ADMIN: [
        ("workflow", "create"),
        ("workflow", "read"),
        ("workflow", "update"),
        ("workflow", "delete"),
        ("workflow", "execute"),
        ("workflow", "share"),
        ("document", "create"),
        ("document", "read"),
        ("document", "update"),
        ("document", "delete"),
        ("document", "share"),
        ("organization", "read"),
        ("organization", "update"),
        ("organization", "share"),
        ("user", "read"),
        ("user", "create"),
        ("user", "update"),
        ("user", "delete"),
        ("agent_task", "create"),
        ("agent_task", "read"),
        ("queue_task", "read"),
        ("queue_task", "update"),
    ],
    auth.ROLE_RESEARCH_MANAGER: [
        ("workflow", "create"),
        ("workflow", "read"),
        ("workflow", "update"),
        ("workflow", "execute"),
        ("workflow", "share"),
        ("document", "read"),
        ("document", "create"),
        ("organization", "read"),
        ("user", "read"),
        ("agent_task", "create"),
        ("agent_task", "read"),
        ("queue_task", "read"),
    ],
    auth.ROLE_WORKFLOW_DEVELOPER: [
        ("workflow", "create"),
        ("workflow", "read"),
        ("workflow", "update"),
        ("workflow", "execute"),
        ("document", "read"),
        ("document", "create"),
        ("organization", "read"),
        ("agent_task", "read"),
        ("queue_task", "read"),
    ],
    auth.ROLE_VIEWER: [
        ("workflow", "read"),
        ("document", "read"),
        ("organization", "read"),
        ("agent_task", "read"),
        ("queue_task", "read"),
    ],
}


def ensure_org_access(user: models.User, target_organization_id: Optional[int]) -> None:
    """Enforce tenant isolation: only Super Admin may access another organization."""
    if user.role == auth.ROLE_SUPER_ADMIN:
        return
    if target_organization_id is None or user.organization_id != target_organization_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have access to this organization's resources",
        )


def check_permission_sync(
    user: models.User,
    resource_type: ResourceType,
    action: Action,
    resource_id: Optional[int] = None,
    db: Session = None,
) -> bool:
    """Synchronous RBAC + resource-level permission check."""
    if not db or not user:
        return False

    # Admins always have role-level access within their org (callers enforce org isolation)
    if auth.is_admin(user):
        return True

    # Check resource-level grants first
    if resource_id:
        accepted_names = [action.value]
        if action == Action.UPDATE:
            accepted_names.append("write")
        resource_perm = db.query(models.ResourcePermission).filter(
            models.ResourcePermission.user_id == user.id,
            models.ResourcePermission.resource_type == resource_type.value,
            models.ResourcePermission.resource_id == resource_id,
            models.ResourcePermission.permission.in_(accepted_names),
        ).first()

        if resource_perm:
            if not resource_perm.expires_at or datetime.utcnow() <= resource_perm.expires_at:
                return True

    # Fall back to DB-backed role permissions when seeded, else DEFAULT_ROLE_PERMISSIONS
    db_perms = _get_db_role_permissions(db, user.role)
    if db_perms is not None:
        return (resource_type.value, action.value) in db_perms

    role_permissions = DEFAULT_ROLE_PERMISSIONS.get(user.role, [])
    for resource, action_name in role_permissions:
        if resource == resource_type.value and action_name == action.value:
            return True

    return False


async def check_permission(
    user: models.User,
    resource_type: ResourceType,
    action: Action,
    resource_id: Optional[int] = None,
    db: Session = None,
) -> bool:
    """Async wrapper around check_permission_sync."""
    return check_permission_sync(user, resource_type, action, resource_id, db)


class PermissionChecker:
    """FastAPI dependency that verifies role/resource permissions."""

    def __init__(
        self,
        resource_type: ResourceType,
        action: Action,
        resource_id_param: Optional[str] = None,
    ):
        self.resource_type = resource_type
        self.action = action
        self.resource_id_param = resource_id_param

    def __call__(
        self,
        request: Request,
        current_user: models.User = Depends(auth.get_current_user),
        db: Session = Depends(get_db),
    ) -> models.User:
        resource_id: Optional[int] = None
        if self.resource_id_param and request is not None:
            raw = request.path_params.get(self.resource_id_param)
            if raw is not None:
                try:
                    resource_id = int(raw)
                except ValueError:
                    resource_id = None

        if not check_permission_sync(current_user, self.resource_type, self.action, resource_id, db):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Permission denied: {self.resource_type.value}:{self.action.value}",
            )
        return current_user


def require_permission(
    resource_type: ResourceType,
    action: Action,
):
    """
    Decorator to protect endpoints with permission checks.
    
    Usage:
        @router.get("/workflows/{workflow_id}")
        @require_permission(ResourceType.WORKFLOW, Action.READ)
        async def get_workflow(workflow_id: int, current_user: models.User = Depends(auth.get_current_user)):
            ...
    """
    def decorator(func: Callable):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            # Extract current_user and db from dependency injection
            current_user: models.User = kwargs.get("current_user")
            db: Session = kwargs.get("db")
            
            if not current_user or not db:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Not authenticated",
                )
            
            # Extract resource_id from route parameters if available
            resource_id = kwargs.get("workflow_id") or kwargs.get("document_id") or kwargs.get("resource_id")
            
            # Check permission
            has_permission = await check_permission(
                current_user,
                resource_type,
                action,
                resource_id,
                db,
            )
            
            if not has_permission:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Permission denied: {resource_type.value}:{action.value}",
                )
            
            return await func(*args, **kwargs)
        
        return wrapper
    return decorator


def require_role(*roles: str):
    """
    Decorator to restrict endpoints to specific roles.
    
    Usage:
        @router.post("/users")
        @require_role("Org Admin", "Research Manager")
        async def create_user(current_user: models.User = Depends(auth.get_current_user)):
            ...
    """
    def decorator(func: Callable):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            current_user: models.User = kwargs.get("current_user")
            
            if not current_user:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Not authenticated",
                )
            
            if current_user.role not in roles:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"This action requires one of these roles: {', '.join(roles)}",
                )
            
            return await func(*args, **kwargs)
        
        return wrapper
    return decorator


def require_organization_access(func: Callable):
    """
    Decorator to ensure user has access to organization.
    Primarily for checking if user is in the same organization.
    """
    @wraps(func)
    async def wrapper(*args, **kwargs):
        current_user: models.User = kwargs.get("current_user")
        org_id = kwargs.get("organization_id")
        
        if not current_user:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Not authenticated",
            )
        
        if org_id and current_user.organization_id != org_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have access to this organization",
            )
        
        return await func(*args, **kwargs)
    
    return wrapper


def log_audit_sync(
    db: Session,
    user: Optional[models.User],
    action: str,
    resource_type: Optional[str] = None,
    resource_id: Optional[int] = None,
    status: str = "success",
    details: Optional[dict] = None,
    request: Optional[Request] = None,
):
    """Synchronously log an audit event for compliance and security tracking."""
    try:
        ip_address = request.client.host if (request and request.client) else None
        user_agent = request.headers.get("user-agent") if request else None
        audit_entry = models.AuditLog(
            user_id=user.id if user else None,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            status=status,
            details=json.dumps(details) if details else None,
            ip_address=ip_address,
            user_agent=user_agent,
        )
        db.add(audit_entry)
        db.commit()
    except Exception as e:
        db.rollback()
        print(f"Error logging audit: {e}")


async def log_audit(
    db: Session,
    user: Optional[models.User],
    action: str,
    resource_type: Optional[str] = None,
    resource_id: Optional[int] = None,
    status: str = "success",
    details: Optional[dict] = None,
    request: Optional[Request] = None,
):
    """Log an audit event for compliance and security tracking."""
    log_audit_sync(db, user, action, resource_type, resource_id, status, details, request)


def _get_db_role_permissions(db: Session, role_name: str) -> Optional[List[tuple]]:
    """Return (resource, action) pairs from Role/Permission tables if roles are seeded."""
    if not db or not role_name:
        return None
    role_obj = db.query(models.Role).filter(models.Role.name == role_name).first()
    if role_obj is None:
        return None
    return [(p.resource, p.action) for p in role_obj.permissions]


def seed_default_rbac(db: Session) -> None:
    """Idempotently seed Role, Permission, and RolePermission rows from DEFAULT_ROLE_PERMISSIONS."""
    perm_cache: dict = {
        (p.resource, p.action): p
        for p in db.query(models.Permission).all()
    }
    role_cache: dict = {
        r.name: r
        for r in db.query(models.Role).all()
    }
    changed = False
    for role_name, pairs in DEFAULT_ROLE_PERMISSIONS.items():
        role_obj = role_cache.get(role_name)
        if role_obj is None:
            role_obj = models.Role(name=role_name, description=f"Built-in {role_name} role")
            db.add(role_obj)
            db.flush()
            role_cache[role_name] = role_obj
            changed = True

        existing_pairs = {(p.resource, p.action) for p in role_obj.permissions}
        for resource, action in pairs:
            perm_obj = perm_cache.get((resource, action))
            if perm_obj is None:
                perm_obj = models.Permission(resource=resource, action=action)
                db.add(perm_obj)
                db.flush()
                perm_cache[(resource, action)] = perm_obj
                changed = True
            if (resource, action) not in existing_pairs:
                role_obj.permissions.append(perm_obj)
                existing_pairs.add((resource, action))
                changed = True
    if changed:
        db.commit()


def get_user_role_permissions(db: Session, user: models.User) -> List[str]:
    """Get all permissions for a user based on their role."""
    db_perms = _get_db_role_permissions(db, user.role)
    role_permissions = db_perms if db_perms is not None else DEFAULT_ROLE_PERMISSIONS.get(user.role, [])
    return [f"{resource}:{action}" for resource, action in role_permissions]


def can_user_perform_action(
    db: Session,
    user: models.User,
    resource_type: str,
    action: str,
) -> bool:
    """Check if user can perform action (simple string-based check)."""
    db_perms = _get_db_role_permissions(db, user.role)
    role_permissions = db_perms if db_perms is not None else DEFAULT_ROLE_PERMISSIONS.get(user.role, [])
    return (resource_type, action) in role_permissions


async def get_current_user_with_permission(
    resource_type: ResourceType,
    action: Action,
    current_user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
) -> models.User:
    """
    Dependency injection: Get current user and verify they have permission.
    """
    has_permission = await check_permission(current_user, resource_type, action, None, db)
    
    if not has_permission:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Permission denied: {resource_type.value}:{action.value}",
        )
    
    return current_user
