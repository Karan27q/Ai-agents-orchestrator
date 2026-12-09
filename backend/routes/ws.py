import asyncio
import json
from fastapi import APIRouter, WebSocket, WebSocketDisconnect, Query, status
from sqlalchemy.orm import Session
from database import SessionLocal
import auth
from ws_manager import manager

router = APIRouter(tags=["websockets"])


def _authenticate_ws_token(token: str) -> int:
    db: Session = SessionLocal()
    try:
        user = auth.get_current_user(token=token, db=db)
        return user.id
    finally:
        db.close()


@router.websocket("/ws/notifications")
async def websocket_notifications(websocket: WebSocket, token: str = Query(None)):
    user_id = None

    if token:
        try:
            user_id = await asyncio.to_thread(_authenticate_ws_token, token)
        except Exception:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return
        await manager.connect(websocket, user_id)
    else:
        # Allow authenticating via the first WebSocket message so JWTs stay out of URLs/logs.
        await websocket.accept()
        try:
            first_msg = await websocket.receive_text()
            payload = json.loads(first_msg)
            msg_token = payload.get("token") if isinstance(payload, dict) else None
            if not msg_token:
                await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
                return
            user_id = await asyncio.to_thread(_authenticate_ws_token, msg_token)
        except Exception:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return
        manager.active_connections.setdefault(user_id, []).append(websocket)

    try:
        await websocket.send_text('{"type":"connected","message":"WebSocket notification channel opened."}')
        while True:
            data = await websocket.receive_text()
            if data.lower() in {"ping", "keepalive"}:
                await websocket.send_text('{"type":"pong"}')
            else:
                await websocket.send_text('{"type":"ack","message":"received"}')
    except WebSocketDisconnect:
        manager.disconnect(websocket, user_id)
    except Exception:
        manager.disconnect(websocket, user_id)
