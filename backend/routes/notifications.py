from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from pydantic import BaseModel, ConfigDict
from typing import List
import datetime

from database import get_db
import models
import auth
from ws_manager import manager as ws_manager

router = APIRouter(prefix="/notifications", tags=["notifications"])

class NotificationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    user_id: int
    message: str
    is_read: bool
    created_at: datetime.datetime

class NotificationReadRequest(BaseModel):
    notification_ids: List[int]

@router.get("", response_model=List[NotificationResponse])
def get_notifications(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    return db.query(models.Notification).filter(
        models.Notification.user_id == current_user.id
    ).order_by(models.Notification.created_at.desc()).all()

@router.post("/read")
def mark_as_read(
    req: NotificationReadRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    notifications = db.query(models.Notification).filter(
        models.Notification.id.in_(req.notification_ids),
        models.Notification.user_id == current_user.id
    ).all()
    
    for notification in notifications:
        notification.is_read = True
        
    db.commit()
    return {"message": f"Successfully marked {len(notifications)} notifications as read."}

# Utility function to add in-app notifications
async def create_notification(db: Session, user_id: int, message: str) -> models.Notification:
    notif = models.Notification(
        user_id=user_id,
        message=message,
        is_read=False
    )
    db.add(notif)
    db.commit()
    db.refresh(notif)

    payload = {
        "type": "notification",
        "notification": {
            "id": notif.id,
            "user_id": notif.user_id,
            "message": notif.message,
            "is_read": notif.is_read,
            "created_at": notif.created_at.isoformat()
        }
    }
    # Await the send: this function is async, so we are already on the event
    # loop. Calling asyncio.create_task() from sync code raised
    # "no running event loop" whenever a worker thread used it.
    await ws_manager.send_personal_message(payload, user_id)
    return notif


def create_notification_sync(db: Session, user_id: int, message: str) -> models.Notification:
    """Persist a notification from synchronous worker threads and push over WebSocket."""
    notif = models.Notification(
        user_id=user_id,
        message=message,
        is_read=False,
    )
    db.add(notif)
    db.commit()
    db.refresh(notif)

    payload = {
        "type": "notification",
        "notification": {
            "id": notif.id,
            "user_id": notif.user_id,
            "message": notif.message,
            "is_read": notif.is_read,
            "created_at": notif.created_at.isoformat(),
        },
    }
    ws_manager.send_personal_message_from_thread(payload, user_id)
    return notif
