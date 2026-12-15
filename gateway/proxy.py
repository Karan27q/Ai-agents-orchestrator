import asyncio
from contextlib import asynccontextmanager
import json
import os
from typing import Optional

from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect, status
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask
import httpx

TARGET_BASE = os.getenv("GATEWAY_TARGET_BASE", "http://localhost:8000/api/v1").rstrip("/")

_HOP_BY_HOP_HEADERS = {
    "content-length",
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
}

_http_client: Optional[httpx.AsyncClient] = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _http_client
    _http_client = httpx.AsyncClient(
        limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
        timeout=httpx.Timeout(connect=10.0, read=None, write=30.0, pool=10.0),
        follow_redirects=False,
    )
    try:
        yield
    finally:
        if _http_client is not None:
            await _http_client.aclose()
            _http_client = None


app = FastAPI(title="API Gateway Proxy", lifespan=lifespan)


async def _get_client() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None or _http_client.is_closed:
        _http_client = httpx.AsyncClient(
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
            timeout=httpx.Timeout(connect=10.0, read=None, write=30.0, pool=10.0),
            follow_redirects=False,
        )
    return _http_client


@app.api_route("/{path:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
async def proxy(path: str, request: Request):
    clean_path = path.lstrip("/")
    if TARGET_BASE.endswith("/api/v1") and clean_path.startswith("api/v1/"):
        clean_path = clean_path[len("api/v1/"):]
    url = f"{TARGET_BASE}/{clean_path}" if clean_path else TARGET_BASE
    headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in (_HOP_BY_HOP_HEADERS | {"host"})
    }
    client = await _get_client()

    upstream_req = client.build_request(
        request.method,
        url,
        headers=headers,
        content=request.stream(),
        params=request.query_params,
    )

    try:
        upstream_resp = await client.send(upstream_req, stream=True)
    except httpx.RequestError as exc:
        return Response(
            content=json.dumps({"detail": f"Gateway request failed: {exc}"}),
            status_code=502,
            media_type="application/json",
        )

    forwarded_headers = {
        key: value
        for key, value in upstream_resp.headers.items()
        if key.lower() not in _HOP_BY_HOP_HEADERS
    }
    content_type = upstream_resp.headers.get("content-type", "")

    if (
        upstream_resp.status_code >= 400
        and "application/json" not in content_type
        and "text/event-stream" not in content_type
    ):
        try:
            raw = await upstream_resp.aread()
        finally:
            await upstream_resp.aclose()
        return Response(
            content=json.dumps(
                {
                    "detail": raw.decode("utf-8", errors="replace").strip()[:200],
                    "status_code": upstream_resp.status_code,
                }
            ),
            status_code=upstream_resp.status_code,
            media_type="application/json",
        )

    return StreamingResponse(
        upstream_resp.aiter_raw(),
        status_code=upstream_resp.status_code,
        headers=forwarded_headers,
        media_type=content_type or None,
        background=BackgroundTask(upstream_resp.aclose),
    )


@app.websocket("/{path:path}")
async def proxy_websocket(path: str, websocket: WebSocket):
    try:
        import websockets
    except ImportError:
        await websocket.close(code=status.WS_1013_TRY_AGAIN_LATER)
        return

    ws_base = TARGET_BASE.replace("https://", "wss://").replace("http://", "ws://")
    clean_path = path.lstrip("/")
    if ws_base.endswith("/api/v1") and clean_path.startswith("api/v1/"):
        clean_path = clean_path[len("api/v1/"):]
    query = websocket.url.query
    upstream_url = (f"{ws_base}/{clean_path}" if clean_path else ws_base) + (f"?{query}" if query else "")

    forwarded_ws_headers = {}
    for hdr in ("authorization", "cookie", "origin"):
        if hdr in websocket.headers:
            forwarded_ws_headers[hdr] = websocket.headers[hdr]
    proto_hdr = websocket.headers.get("sec-websocket-protocol")
    subprotocols = [p.strip() for p in proto_hdr.split(",") if p.strip()] if proto_hdr else None

    try:
        async with websockets.connect(
            upstream_url,
            extra_headers=forwarded_ws_headers or None,
            subprotocols=subprotocols,
        ) as upstream_ws:
            await websocket.accept()

            async def client_to_upstream():
                try:
                    while True:
                        msg = await websocket.receive()
                        if msg.get("type") == "websocket.disconnect":
                            await upstream_ws.close()
                            break
                        if msg.get("text") is not None:
                            await upstream_ws.send(msg["text"])
                        elif msg.get("bytes") is not None:
                            await upstream_ws.send(msg["bytes"])
                except WebSocketDisconnect:
                    await upstream_ws.close()

            async def upstream_to_client():
                try:
                    async for msg in upstream_ws:
                        if isinstance(msg, bytes):
                            await websocket.send_bytes(msg)
                        else:
                            await websocket.send_text(msg)
                except Exception:
                    pass

            tasks = {
                asyncio.create_task(client_to_upstream()),
                asyncio.create_task(upstream_to_client()),
            }
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
    except Exception:
        try:
            await websocket.close(code=status.WS_1011_INTERNAL_ERROR)
        except Exception:
            pass
