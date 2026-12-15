import json
import asyncio
from functools import partial
import httpx
import re
import datetime
import threading
import weakref
from typing import Dict, Any, List, Optional, Set
from sqlalchemy.orm import Session
import os

import gemini_client

from database import get_db_context

import models
import error_handler
import llm_fallback
import url_safety
import vector_store

# Per-event-loop HTTP client pool for connection reuse (safe across loops/tests)
_http_clients: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient]" = weakref.WeakKeyDictionary()
_client_lock = threading.Lock()


class PermanentWorkflowError(RuntimeError):
    """Raised when a workflow node fails with a non-retryable error."""
    is_retryable = False


async def get_http_client() -> httpx.AsyncClient:
    """Get or create a pooled HTTP client bound to the current running event loop."""
    loop = asyncio.get_running_loop()
    with _client_lock:
        client = _http_clients.get(loop)
        if client is None or client.is_closed:
            limits = httpx.Limits(
                max_connections=100,
                max_keepalive_connections=20,
                keepalive_expiry=30.0,
            )
            client = httpx.AsyncClient(
                limits=limits,
                timeout=httpx.Timeout(30.0, connect=10.0),
                http2=True,
            )
            _http_clients[loop] = client
        return client


async def close_http_clients() -> None:
    """Close the pooled HTTP client for the current running event loop."""
    loop = asyncio.get_running_loop()
    with _client_lock:
        client = _http_clients.pop(loop, None)
    if client is not None and not client.is_closed:
        await client.aclose()

_background_tasks: Set[asyncio.Task] = set()
MAX_DELAY_SECONDS = int(os.getenv("MAX_DELAY_SECONDS", "300"))


class WorkflowExecutionEngine:
    def __init__(self, db: Session, run_id: int):
        self.db = db
        self.run_id = run_id
        self.organization_id: Optional[int] = None
        self.node_outputs: Dict[str, Any] = {}
        self.logs: List[str] = []
        self.log_flush_count = 0
        self.permanent_failure: bool = False

    def log(self, message: str):
        """Log with batch flushing to reduce database writes."""
        timestamp = datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        log_line = f"[{timestamp}] {message}"
        self.logs.append(log_line)
        print(log_line)
        
        # Batch log writes - only flush every 10 logs
        self.log_flush_count += 1
        if self.log_flush_count >= 10:
            self._flush_logs()
            self.log_flush_count = 0

    def _flush_logs(self):
        """Flush accumulated logs to database."""
        try:
            run = self.db.query(models.WorkflowRun).filter(
                models.WorkflowRun.id == self.run_id
            ).first()
            if run:
                run.logs = "\n".join(self.logs)
                self.db.commit()
        except Exception as e:
            try:
                self.db.rollback()
            except Exception:
                pass
            print(f"Error flushing logs: {e}")

    def resolve_variables(self, text: str) -> str:
        """Replaces placeholders like {{node_id.field.nested}} with values from self.node_outputs."""
        if not text:
            return ""

        def replacer(match):
            parts = [p.strip() for p in match.group(1).split(".") if p.strip()]
            if not parts:
                return match.group(0)

            node_id = parts[0]
            if node_id not in self.node_outputs:
                return match.group(0)

            val: Any = self.node_outputs[node_id]
            fields = parts[1:] if len(parts) > 1 else (["output"] if isinstance(val, dict) and "output" in val else [])
            for seg in fields:
                if isinstance(val, dict) and seg in val:
                    val = val[seg]
                elif isinstance(val, list) and seg.isdigit() and 0 <= int(seg) < len(val):
                    val = val[int(seg)]
                else:
                    return match.group(0)

            if isinstance(val, (dict, list)):
                return json.dumps(val)
            return str(val)

        return re.sub(r"\{\{([^}]+)\}\}", replacer, str(text))

    async def execute(self):
        self.log(f"Starting workflow execution run #{self.run_id}")
        run = self.db.query(models.WorkflowRun).filter(
            models.WorkflowRun.id == self.run_id
        ).first()
        if not run:
            self.log("Workflow run record not found. Aborting.")
            return

        run.status = "running"
        self.db.commit()

        try:
            workflow = run.workflow
            self.organization_id = getattr(workflow, "organization_id", None)
            workflow_data = json.loads(workflow.workflow_json)
            
            nodes = workflow_data.get("nodes", [])
            edges = workflow_data.get("edges", [])
            
            # Map nodes by ID
            node_map = {n["id"]: n for n in nodes}
            
            # Build graph and adjacency list
            adj_list: Dict[str, List[Dict[str, Any]]] = {n["id"]: [] for n in nodes}
            in_degree: Dict[str, int] = {n["id"]: 0 for n in nodes}

            for edge in edges:
                source = edge.get("source")
                target = edge.get("target")
                if source in adj_list and target in in_degree:
                    adj_list[source].append(edge)
                    in_degree[target] += 1

            # Cycle detection using Kahn's algorithm before executing any node
            topo_in = dict(in_degree)
            topo_q = [nid for nid, deg in topo_in.items() if deg == 0]
            topo_visited = 0
            while topo_q:
                curr = topo_q.pop(0)
                topo_visited += 1
                for edge in adj_list[curr]:
                    nxt = edge["target"]
                    topo_in[nxt] -= 1
                    if topo_in[nxt] == 0:
                        topo_q.append(nxt)

            if topo_visited < len(node_map):
                self.permanent_failure = True
                self.log("ERROR: Workflow graph contains a cycle. Aborting execution.")
                run.status = "failed"
                run.completed_at = datetime.datetime.utcnow()
                self._flush_logs()
                self.db.commit()
                return

            # Execute DAG in topological waves so independent branches run concurrently
            # while diamond/merge nodes still wait for all incoming dependencies.
            remaining_deps = dict(in_degree)
            activated: Dict[str, bool] = {
                nid: (deg == 0) for nid, deg in in_degree.items()
            }
            queue = [nid for nid, deg in in_degree.items() if deg == 0]
            executed_count = 0

            async def _run_active_node(nid: str):
                node = node_map[nid]
                self.log(f"Running node: '{node.get('data', {}).get('label', nid)}' (type: {node.get('type')})")
                output = await self.run_node(node)
                return nid, node, output

            while queue:
                wave_ids = list(queue)
                queue.clear()

                active_ids: List[str] = []
                for current_id in wave_ids:
                    if not activated.get(current_id, False):
                        self.log(f"Skipping unreachable branch node '{current_id}'.")
                        for edge in adj_list[current_id]:
                            neighbor = edge["target"]
                            remaining_deps[neighbor] -= 1
                            if remaining_deps[neighbor] == 0:
                                queue.append(neighbor)
                    else:
                        active_ids.append(current_id)

                if not active_ids:
                    continue

                executed_count += len(active_ids)
                try:
                    if len(active_ids) == 1:
                        wave_results = [await _run_active_node(active_ids[0])]
                    else:
                        wave_results = await asyncio.gather(*[_run_active_node(nid) for nid in active_ids])
                except Exception as e:
                    if isinstance(e, (ValueError, url_safety.UnsafeURLError)) or getattr(e, "is_retryable", True) is False:
                        self.permanent_failure = True
                    try:
                        self.db.rollback()
                    except Exception:
                        pass
                    self.log(f"ERROR executing workflow wave {active_ids}: {str(e)}")
                    run = self.db.query(models.WorkflowRun).filter(
                        models.WorkflowRun.id == self.run_id
                    ).first()
                    if run:
                        run.status = "failed"
                        run.completed_at = datetime.datetime.utcnow()
                    self._flush_logs()
                    self.db.commit()
                    await self._notify_owner(workflow, run)
                    return

                for current_id, node, output in wave_results:
                    self.node_outputs[current_id] = output
                    self.log(f"Node '{current_id}' completed. Output: {str(output)[:150]}...")

                    active_branch: Optional[str] = None
                    if node.get("type") == "conditional":
                        active_branch = output.get("branch", "true")
                        self.log(f"Conditional path evaluated to: '{active_branch}' branch.")

                    for edge in adj_list[current_id]:
                        neighbor = edge["target"]
                        edge_activates = True
                        if active_branch is not None:
                            source_handle = edge.get("sourceHandle") or "true"
                            edge_activates = source_handle == active_branch

                        if edge_activates:
                            activated[neighbor] = True

                        remaining_deps[neighbor] -= 1
                        if remaining_deps[neighbor] == 0:
                            queue.append(neighbor)

            self.log(f"Workflow execution completed. Executed {executed_count} nodes.")
            run.status = "completed"
            run.completed_at = datetime.datetime.utcnow()
            run.results = json.dumps(self.node_outputs)
            self._flush_logs()
            self.db.commit()
            await self._notify_owner(workflow, run)

        except Exception as e:
            if isinstance(e, (ValueError, json.JSONDecodeError, KeyError, url_safety.UnsafeURLError)) or getattr(e, "is_retryable", True) is False:
                self.permanent_failure = True
            try:
                self.db.rollback()
            except Exception:
                pass
            self.log(f"Critical execution failure: {str(e)}")
            run = self.db.query(models.WorkflowRun).filter(
                models.WorkflowRun.id == self.run_id
            ).first()
            if run:
                run.status = "failed"
                run.completed_at = datetime.datetime.utcnow()
                self._flush_logs()
                self.db.commit()
                await self._notify_owner(run.workflow, run)

    async def _notify_owner(self, workflow: Optional[models.Workflow], run: models.WorkflowRun):
        if not workflow or not workflow.created_by:
            return
        try:
            from routes.notifications import create_notification
            await create_notification(
                self.db,
                workflow.created_by,
                f"Workflow '{workflow.name}' (Run #{run.id}) {run.status}.",
            )
        except Exception as exc:
            print(f"Notification error: {exc}")

    async def run_node(self, node: Dict[str, Any]) -> Dict[str, Any]:
        node_type = node.get("type")
        node_data = node.get("data", {})
        
        if node_type == "trigger":
            return {"status": "triggered", "timestamp": str(datetime.datetime.utcnow())}
            
        elif node_type == "http_request":
            url = self.resolve_variables(node_data.get("url", ""))
            method = node_data.get("method", "GET").upper()
            headers_raw = node_data.get("headers", "{}")
            body_raw = node_data.get("body", "")
            
            try:
                headers = json.loads(self.resolve_variables(headers_raw))
            except Exception:
                headers = {}
                
            body = self.resolve_variables(body_raw)
            
            self.log(f"HTTP {method} {url}")

            # Validate target URL against SSRF rules before connecting
            await url_safety.async_validate_outbound_url(url)

            # Use pooled client instead of creating new one
            client = await get_http_client()
            supported_methods = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"}
            if method not in supported_methods:
                raise ValueError(f"Unsupported HTTP method: {method}")

            is_json_ct = any(
                k.lower() == "content-type" and "application/json" in str(v).lower()
                for k, v in headers.items()
            )
            try:
                if method in {"GET", "HEAD"}:
                    response = await url_safety.safe_request(client, method, url, headers=headers)
                elif method in {"POST", "PUT", "PATCH", "DELETE"}:
                    if not body and method == "DELETE":
                        response = await url_safety.safe_request(client, method, url, headers=headers)
                    elif is_json_ct:
                        try:
                            json_body = json.loads(body)
                            response = await url_safety.safe_request(client, method, url, headers=headers, json=json_body)
                        except Exception:
                            response = await url_safety.safe_request(client, method, url, headers=headers, content=body)
                    else:
                        response = await url_safety.safe_request(client, method, url, headers=headers, content=body)
                
                try:
                    resp_json = response.json()
                    body_payload: Dict[str, Any] = {"data": resp_json}
                except Exception:
                    body_payload = {"text": response.text[:1000]}

                if response.status_code >= 400:
                    category, desc = error_handler.categorize_http_error(
                        response.status_code, response.text[:200]
                    )
                    self.log(f"[HTTP {category.value.upper()}] {response.status_code}: {desc}")
                    return {
                        "status_code": response.status_code,
                        **body_payload,
                        "error": {
                            "category": category.value,
                            "description": desc,
                            "is_retryable": category in [
                                error_handler.ErrorCategory.TRANSIENT,
                                error_handler.ErrorCategory.RATE_LIMITED,
                                error_handler.ErrorCategory.TIMEOUT,
                            ],
                        },
                    }

                return {
                    "status_code": response.status_code,
                    **body_payload,
                }
            except url_safety.UnsafeURLError:
                raise
            except httpx.TimeoutException as e:
                error_obj = error_handler.WorkflowError(
                    message=f"HTTP request timeout to {url}",
                    category=error_handler.ErrorCategory.TIMEOUT,
                    original_error=e,
                )
                self.log(f"[TIMEOUT] {error_obj.message}")
                raise RuntimeError(f"HTTP request timeout to {url}")
            except Exception as e:
                error_obj = error_handler.WorkflowError(
                    message=f"HTTP request failed: {str(e)}",
                    category=error_handler.ErrorCategory.TRANSIENT,
                    original_error=e,
                )
                self.log(f"[HTTP ERROR] {str(e)}")
                raise RuntimeError(f"HTTP request failed: {str(e)}")
                    
        elif node_type == "llm_prompt":
            prompt_template = node_data.get("prompt", "")
            resolved_prompt = self.resolve_variables(prompt_template)

            use_rag_raw = node_data.get("use_rag", True)
            use_rag = use_rag_raw if isinstance(use_rag_raw, bool) else str(use_rag_raw).strip().lower() not in {"0", "false", "no"}
            sources: List[Dict[str, Any]] = []
            system_instruction = ""

            if use_rag and self.organization_id is not None:
                rag_query = self.resolve_variables(node_data.get("rag_query", "")).strip() or resolved_prompt
                try:
                    rag_top_k = max(1, min(int(node_data.get("rag_top_k", 5)), 20))
                except (TypeError, ValueError):
                    rag_top_k = 5
                rag_doc_id = node_data.get("document_id")
                try:
                    rag_doc_id = int(rag_doc_id) if rag_doc_id is not None else None
                except (TypeError, ValueError):
                    rag_doc_id = None

                contexts = vector_store.retrieve_context(
                    self.db,
                    rag_query,
                    self.organization_id,
                    k=rag_top_k,
                    document_id=rag_doc_id,
                )
                context_text, sources = vector_store.format_rag_context(contexts)
                if context_text:
                    self.log(f"Retrieved {len(sources)} RAG source(s) for organization {self.organization_id}.")
                    system_instruction = (
                        "Use the following retrieved organization documents as grounded context when answering. "
                        "Cite relevant sources by filename using [Source N].\n\n"
                        f"{context_text}"
                    )

            self.log(f"Executing LLM prompt: {resolved_prompt[:100]}...")
            
            gemini_key = os.getenv("GEMINI_API_KEY") or None
            if not gemini_key and not llm_fallback.is_backup_configured():
                self.log("[INFO] No LLM provider configured, using mock response")
                await asyncio.sleep(1.5)
                return {"text": f"[Mock LLM Response]: {resolved_prompt}", "sources": sources}

            try:
                loop = asyncio.get_running_loop()
                text, provider_used, _ = await loop.run_in_executor(
                    None,
                    partial(
                        llm_fallback.generate_with_fallback,
                        resolved_prompt,
                        system_instruction=system_instruction,
                        gemini_api_key=gemini_key,
                        log_fn=self.log,
                        organization_id=self.organization_id,
                    ),
                )
                return {"text": text, "provider": provider_used, "sources": sources}
            except Exception as last_error:
                last_category = getattr(
                    last_error,
                    "last_error_category",
                    error_handler.categorize_gemini_error(last_error)[0],
                )
                attempted = getattr(
                    last_error,
                    "attempted_models",
                    error_handler.get_available_gemini_models(),
                )
                error_obj = error_handler.WorkflowError(
                    message="All LLM providers/models failed",
                    category=last_category,
                    original_error=last_error,
                    context={
                        "attempted_models": attempted,
                        "prompt_length": len(resolved_prompt),
                    }
                )
                self.log(f"[ERROR] LLM Failed: {json.dumps(error_obj.to_dict(), indent=2)}")
                if last_category in (
                    error_handler.ErrorCategory.AUTH_ERROR,
                    error_handler.ErrorCategory.PERMANENT,
                ):
                    raise PermanentWorkflowError(f"LLM node failed: {error_obj.original_error}")
                raise RuntimeError(f"LLM node failed: {error_obj.original_error}")
            
                
        elif node_type == "delay":
            seconds = int(node_data.get("seconds", 1))
            if seconds < 0 or seconds > MAX_DELAY_SECONDS:
                raise ValueError(f"Delay duration must be between 0 and {MAX_DELAY_SECONDS} seconds.")
            self.log(f"Sleeping for {seconds} seconds...")
            await asyncio.sleep(seconds)
            return {"status": f"slept {seconds}s"}
            
        elif node_type == "slack_message":
            webhook_url = self.resolve_variables(node_data.get("webhook_url", ""))
            message_text = self.resolve_variables(node_data.get("message", ""))
            
            if not webhook_url:
                self.log("Slack Webhook URL is empty. Skipping.")
                return {"status": "skipped", "reason": "empty webhook url"}

            await url_safety.async_validate_outbound_url(webhook_url)
            self.log(f"Posting to Slack: {message_text[:100]}...")
            client = await get_http_client()
            try:
                resp = await url_safety.safe_request(client, "POST", webhook_url, json={"text": message_text})
                return {
                    "status_code": resp.status_code,
                    "text": resp.text[:500]
                }
            except url_safety.UnsafeURLError:
                raise
            except Exception as e:
                raise RuntimeError(f"Slack post failed: {str(e)}")
                
        elif node_type == "conditional":
            ref_val = self.resolve_variables(node_data.get("reference_value", ""))
            comp_val = self.resolve_variables(node_data.get("comparison_value", ""))
            operator = node_data.get("operator", "equals")
            
            self.log(f"Evaluating conditional: '{ref_val}' {operator} '{comp_val}'")
            
            ref_s = str(ref_val).strip()
            comp_s = str(comp_val).strip()
            is_true = False
            if operator == "equals":
                is_true = ref_s == comp_s
            elif operator == "not_equals":
                is_true = ref_s != comp_s
            elif operator == "contains":
                is_true = comp_s in ref_s
            elif operator == "not_contains":
                is_true = comp_s not in ref_s
            elif operator == "greater_than":
                try:
                    is_true = float(ref_s) > float(comp_s)
                except ValueError:
                    is_true = False
            elif operator == "less_than":
                try:
                    is_true = float(ref_s) < float(comp_s)
                except ValueError:
                    is_true = False
            elif operator == "regex":
                try:
                    is_true = bool(re.search(comp_s, ref_s))
                except re.error as exc:
                    raise ValueError(f"Invalid conditional regex '{comp_s}': {exc}") from exc
                
            return {"branch": "true" if is_true else "false"}
            
        else:
            raise ValueError(f"Unknown node type: {node_type}")

def start_workflow_run(run_id: int):
    """Start workflow execution in the background using a dedicated DB session."""
    async def _background_execution():
        with get_db_context() as db:
            engine = WorkflowExecutionEngine(db, run_id)
            await engine.execute()

    try:
        loop = asyncio.get_running_loop()
        task = loop.create_task(_background_execution())
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)
    except RuntimeError:
        background_loop = asyncio.new_event_loop()

        def run_loop(loop: asyncio.AbstractEventLoop):
            asyncio.set_event_loop(loop)
            loop.run_forever()

        thread = threading.Thread(
            target=run_loop,
            args=(background_loop,),
            daemon=True
        )
        thread.start()
        asyncio.run_coroutine_threadsafe(_background_execution(), background_loop)
