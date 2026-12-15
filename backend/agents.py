import os
import json
import asyncio
import threading
import weakref
from typing import AsyncGenerator, Callable, List, Dict, Any, Optional

import gemini_client
import llm_fallback
import vector_store

LLM_CONCURRENCY = int(os.getenv("LLM_CONCURRENCY", "3"))
_loop_semaphores: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = weakref.WeakKeyDictionary()
_semaphore_lock = threading.Lock()


def _get_llm_semaphore() -> asyncio.Semaphore:
    """Return an asyncio.Semaphore bound to the current running event loop."""
    loop = asyncio.get_running_loop()
    with _semaphore_lock:
        sem = _loop_semaphores.get(loop)
        if sem is None:
            sem = asyncio.Semaphore(LLM_CONCURRENCY)
            _loop_semaphores[loop] = sem
        return sem


class ResearchAgentOrchestrator:
    def __init__(self, model_name: Optional[str] = None):
        self.model_name = model_name
        self.api_available = llm_fallback.any_provider_configured()

    async def _call_llm(
        self,
        prompt: str,
        system_instruction: str = "",
        organization_id: Optional[int] = None,
    ) -> str:
        if not llm_fallback.any_provider_configured():
            await asyncio.sleep(0.3)
            if "Planner" in system_instruction:
                result = json.dumps({
                    "outline": [
                        "1. Overview and Core Drivers",
                        "2. Market Growth & Opportunities",
                        "3. Challenges and Future Trends",
                    ]
                })
            elif "Critic" in system_instruction:
                result = "The research is solid but needs more specific statistics on early-stage funding and regulatory challenges."
            elif "Writer" in system_instruction:
                result = "## Final Research Report\n\n### 1. Overview\nAI startups in India are growing rapidly [1]...\n\n### References\n[1] NASSCOM Deeptech Report 2025"
            else:
                result = f"Mock response for prompt: {prompt[:50]}..."
            return result

        async with _get_llm_semaphore():
            loop = asyncio.get_running_loop()
            text, _, _ = await loop.run_in_executor(
                None,
                lambda: llm_fallback.generate_with_fallback(
                    prompt,
                    system_instruction=system_instruction,
                    preferred_model=self.model_name,
                    organization_id=organization_id,
                ),
            )
            return text

    async def _stream_llm(
        self,
        prompt: str,
        system_instruction: str = "",
        organization_id: Optional[int] = None,
    ) -> AsyncGenerator[str, None]:
        if not llm_fallback.any_provider_configured():
            mock = "## Final Research Report\n\n(Mock streamed report content.)"
            for i in range(0, len(mock), 64):
                yield mock[i : i + 64]
                await asyncio.sleep(0.02)
            return

        queue: asyncio.Queue[tuple] = asyncio.Queue()
        loop = asyncio.get_running_loop()
        stop_event = threading.Event()

        def producer():
            try:
                for chunk in llm_fallback.stream_with_fallback(
                    prompt,
                    system_instruction=system_instruction,
                    preferred_model=self.model_name,
                    organization_id=organization_id,
                ):
                    if stop_event.is_set():
                        break
                    if chunk:
                        loop.call_soon_threadsafe(queue.put_nowait, ("chunk", chunk))
            except Exception as e:
                loop.call_soon_threadsafe(queue.put_nowait, ("error", e))
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, ("done", None))

        async with _get_llm_semaphore():
            threading.Thread(target=producer, daemon=True).start()
            try:
                while True:
                    kind, payload = await queue.get()
                    if kind == "done":
                        break
                    if kind == "error":
                        raise payload
                    yield payload
            finally:
                stop_event.set()

    def _retrieve_org_context(
        self,
        topic: str,
        organization_id: Optional[int],
        db: Any = None,
        db_session_factory: Any = None,
        rag_k: int = 5,
    ):
        if organization_id is None or (db is None and db_session_factory is None):
            return "", []
        if db is not None:
            contexts = vector_store.retrieve_context(db, topic, organization_id, k=rag_k)
            return vector_store.format_rag_context(contexts)
        with db_session_factory() as session:
            contexts = vector_store.retrieve_context(session, topic, organization_id, k=rag_k)
            return vector_store.format_rag_context(contexts)

    async def run_research_flow(
        self,
        topic: str,
        status_callback: Callable[[str, str], Any] = None,
        organization_id: Optional[int] = None,
        db: Any = None,
        db_session_factory: Any = None,
        rag_k: int = 5,
    ) -> AsyncGenerator[Dict[str, Any], None]:
        async def send_status(agent: str, msg: str, data: Any = None):
            if status_callback:
                if asyncio.iscoroutinefunction(status_callback):
                    await status_callback(agent, msg)
                else:
                    status_callback(agent, msg)
            yield {"type": "status", "agent": agent, "message": msg, "data": data}

        # 0. MULTI-TENANT RAG RETRIEVAL
        rag_context_text, sources = self._retrieve_org_context(
            topic,
            organization_id=organization_id,
            db=db,
            db_session_factory=db_session_factory,
            rag_k=rag_k,
        )
        if sources:
            async for item in send_status(
                "Knowledge Base",
                f"Retrieved {len(sources)} relevant passage(s) from organization documents.",
                {"sources": sources},
            ):
                yield item
            yield {"type": "sources", "sources": sources}

        # 1. PLANNER
        async for item in send_status("Planner Agent", f"Creating research outline for: '{topic}'"):
            yield item

        planner_instruction = (
            "You are a Planner Agent. Create a structured outline (in JSON format) for research on the user's topic. "
            "Respond ONLY with a JSON object containing an 'outline' list of sections to research. "
            'Example: { "outline": ["Section 1", "Section 2"] }'
        )
        planner_resp = await self._call_llm(
            f"Topic: {topic}",
            system_instruction=planner_instruction,
            organization_id=organization_id,
        )

        try:
            cleaned_resp = planner_resp.strip()
            if cleaned_resp.startswith("```json"):
                cleaned_resp = cleaned_resp[7:]
            if cleaned_resp.endswith("```"):
                cleaned_resp = cleaned_resp[:-3]
            outline_data = json.loads(cleaned_resp.strip())
            outline = outline_data.get("outline", [topic])
        except Exception:
            outline = [
                f"General overview of {topic}",
                f"Key details of {topic}",
                f"Future perspectives of {topic}",
            ]

        async for item in send_status("Planner Agent", "Research outline finalized.", {"outline": outline}):
            yield item

        # 2. RESEARCH (parallel sections)
        research_instruction = (
            "You are an expert Research Agent. Research the provided subtopic. "
            "Output clear, factual notes, statistics, and references if possible. Be concise."
        )

        async for item in send_status(
            "Research Agent", f"Gathering facts for {len(outline)} sections in parallel..."
        ):
            yield item

        async def research_section(index: int, section: str):
            prompt = f"Research Topic: {topic}\nSection: {section}"
            if rag_context_text:
                prompt += (
                    "\n\nOrganization Knowledge Base Context (cite as [Source N] where applicable):\n"
                    f"{rag_context_text}"
                )
            notes = await self._call_llm(
                prompt,
                system_instruction=research_instruction,
                organization_id=organization_id,
            )
            return index, section, notes

        tasks = [asyncio.create_task(research_section(i, s)) for i, s in enumerate(outline)]
        research_results: List[Optional[tuple]] = [None] * len(outline)

        try:
            for finished in asyncio.as_completed(tasks):
                idx, section, notes = await finished
                research_results[idx] = (section, notes)
                async for item in send_status(
                    "Research Agent", f"Completed Section {idx + 1}: '{section}'"
                ):
                    yield item
        except Exception:
            for t in tasks:
                if not t.done():
                    t.cancel()
            raise

        research_notes = [
            f"### Research notes for {section}:\n{notes}"
            for section, notes in research_results
        ]
        combined_notes = "\n\n".join(research_notes)

        async for item in send_status("Research Agent", "Fact gathering completed."):
            yield item

        # 3. CRITIC
        async for item in send_status(
            "Critic Agent", "Reviewing gathered research notes for completeness and bias"
        ):
            yield item

        critic_instruction = (
            "You are a Critic Agent. Evaluate the gathered research notes. "
            "Identify missing aspects, gaps in logic, or details that require additional verification."
        )
        criticism = await self._call_llm(
            f"Topic: {topic}\n\nGathered Notes:\n{combined_notes}",
            system_instruction=critic_instruction,
            organization_id=organization_id,
        )
        async for item in send_status("Critic Agent", f"Critique complete: {criticism[:150]}..."):
            yield item

        # 4. WRITER + CITATION (merged)
        async for item in send_status(
            "Writer Agent", "Writing final report with citations..."
        ):
            yield item

        writer_instruction = (
            "You are a Writer Agent. Write a professional, comprehensive, well-structured markdown report "
            "using the gathered notes and address the Critic's feedback. "
            "Include inline citations (e.g. [1], [2] or [Source 1]) and a References section at the end."
        )
        writer_prompt = (
            f"Topic: {topic}\n\nNotes:\n{combined_notes}\n\nCritic Feedback:\n{criticism}"
        )
        if rag_context_text:
            writer_prompt += f"\n\nRetrieved Organization Sources:\n{rag_context_text}"

        final_parts: List[str] = []
        async for token in self._stream_llm(
            writer_prompt,
            system_instruction=writer_instruction,
            organization_id=organization_id,
        ):
            final_parts.append(token)
            yield {"type": "token", "content": token}

        final_report = "".join(final_parts)
        async for item in send_status("Writer Agent", "Report finalized with full citations."):
            yield item

        yield {"type": "completed", "report": final_report, "sources": sources}
