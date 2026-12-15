import asyncio
import json
from typing import Dict, List, Optional
from fastapi import WebSocket, WebSocketDisconnect


class ConnectionManager:
    def __init__(self):
        self.active_connections: Dict[int, List[WebSocket]] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def set_event_loop(self, loop: Optional[asyncio.AbstractEventLoop]) -> None:
        self._loop = loop

    async def connect(self, websocket: WebSocket, user_id: int):
        await websocket.accept()
        self.active_connections.setdefault(user_id, []).append(websocket)

    def disconnect(self, websocket: WebSocket, user_id: int):
        connections = self.active_connections.get(user_id, [])
        if websocket in connections:
            connections.remove(websocket)
        if not connections:
            self.active_connections.pop(user_id, None)

    async def send_personal_message(self, message: dict, user_id: int):
        connections = self.active_connections.get(user_id, [])
        data = json.dumps(message)
        for connection in connections[:]:
            try:
                await connection.send_text(data)
            except WebSocketDisconnect:
                self.disconnect(connection, user_id)
            except Exception:
                self.disconnect(connection, user_id)

    def send_personal_message_from_thread(self, message: dict, user_id: int) -> None:
        """Schedule a WebSocket push onto the main event loop from a sync worker thread."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        if not self.active_connections.get(user_id):
            return
        try:
            asyncio.run_coroutine_threadsafe(self.send_personal_message(message, user_id), loop)
        except Exception:
            pass

    async def broadcast(self, message: dict):
        data = json.dumps(message)
        for user_id, connections in list(self.active_connections.items()):
            for connection in connections[:]:
                try:
                    await connection.send_text(data)
                except WebSocketDisconnect:
                    self.disconnect(connection, user_id)
                except Exception:
                    self.disconnect(connection, user_id)


manager = ConnectionManager()
