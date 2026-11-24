import logging
import time
from typing import List, Dict, Any, Optional
import httpx

from app.core.config import GROQ_API_KEY, GROQ_MODEL, GROQ_API_BASE_URL
from app.rag.hybrid import FusedEvidence

logger = logging.getLogger(__name__)


class AnswerGenerator:
    """
    Evidence-grounded answer generator for repository questions.
    Synthesizes structural Graph RAG facts, exact source lines, and code chunks.
    Supports Groq cloud LLMs (e.g. Qwen, Llama) and local LLMs (Ollama) with a robust grounded synthesizer fallback.
    """

    def __init__(
        self,
        groq_api_key: Optional[str] = None,
        groq_model: Optional[str] = None,
        local_llm_url: Optional[str] = None,
        model_name: str = "qwen2.5-coder"
    ):
        self.groq_api_key = groq_api_key if groq_api_key is not None else GROQ_API_KEY
        self.groq_model = groq_model or GROQ_MODEL
        self.local_llm_url = local_llm_url
        self.model_name = model_name

    def generate_answer(
        self,
        query: str,
        evidence: List[FusedEvidence],
        history: Optional[List[Dict[str, str]]] = None,
        unsupported_feedback: Optional[List[str]] = None
    ) -> str:
        if not evidence:
            return (
                f"I could not find sufficient repository evidence to answer the question: '{query}'. "
                "The requested symbols or components do not appear to exist in this repository's indexed codebase."
            )

        # 1. Attempt Groq Cloud LLM if API key is configured
        if self.groq_api_key:
            try:
                answer = self._call_groq_llm(query, evidence, history, unsupported_feedback)
                if answer and answer.strip():
                    return answer.strip()
            except Exception as e:
                logger.warning(f"Groq LLM call error: {e}; falling back to grounded synthesizer")

        # 2. Attempt local LLM call if endpoint is active
        if self.local_llm_url:
            try:
                answer = self._call_local_llm(query, evidence, history, unsupported_feedback)
                if answer and answer.strip():
                    return answer.strip()
            except Exception:
                pass  # Fall back to grounded evidence synthesizer

        # 3. Deterministic Evidence-Grounded Synthesizer
        return self._synthesize_grounded_answer(query, evidence, history)

    def _call_groq_llm(
        self,
        query: str,
        evidence: List[FusedEvidence],
        history: Optional[List[Dict[str, str]]],
        unsupported_feedback: Optional[List[str]]
    ) -> str:
        system_content = (
            "You are Prathiksha, an expert AI Repository Intelligence assistant. "
            "You answer questions about the repository codebase using ONLY the provided code evidence and structural graph relationships.\n"
            "Guidelines:\n"
            "1. Answer clearly, accurately, and directly address the user's question.\n"
            "2. Explicitly mention the full repository file paths (e.g. `src/services/paymentService.js`) and line ranges from the evidence headers where functions/classes/components are defined or imported.\n"
            "3. If relevant, explain callers, dependencies, or connected tests shown in the graph context.\n"
            "4. Do NOT hallucinate or speculate about files or functions not present in the evidence.\n"
            "5. Format your response cleanly using GitHub-flavored Markdown."
        )

        evidence_blocks = []
        for idx, e in enumerate(evidence[:5], 1):
            block = [f"### Evidence [{idx}]: `{e.file_path}` (Lines {e.start_line}-{e.end_line})"]
            if e.symbol_name:
                block.append(f"Symbol: {e.symbol_type} `{e.symbol_name}`")
            if e.graph_context:
                ctx = e.graph_context
                rel = ctx.get("relation_type", "")
                node = ctx.get("node_id", "")
                direction = ctx.get("direction", "")
                block.append(f"Graph Relation: {direction} ({rel}) with `{node}`")
            truncated_content = e.content[:1000] if len(e.content) > 1000 else e.content
            block.append(f"```{e.language or 'javascript'}\n{truncated_content}\n```")
            evidence_blocks.append("\n".join(block))

        evidence_str = "\n\n".join(evidence_blocks)

        user_content = f"### REPOSITORY EVIDENCE:\n{evidence_str}\n\n"
        if unsupported_feedback:
            user_content += (
                f"NOTE: In a previous attempt, these claims could not be verified from repository evidence: "
                f"{', '.join(unsupported_feedback)}. Do NOT make ungrounded claims.\n\n"
            )
        user_content += f"### USER QUESTION:\n{query}"

        messages = [{"role": "system", "content": system_content}]
        if history:
            for turn in history[-6:]:
                role = turn.get("role", "user")
                if role in ("user", "assistant"):
                    messages.append({"role": role, "content": turn.get("content", "")})

        messages.append({"role": "user", "content": user_content})

        url = f"{GROQ_API_BASE_URL.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.groq_api_key}",
            "Content-Type": "application/json"
        }

        # Candidate models to try in order (fallback to openai/gpt-oss if primary model hits rate limit or error)
        candidate_models = []
        for m in [self.groq_model, "openai/gpt-oss-120b", "openai/gpt-oss-20b"]:
            if m and m not in candidate_models:
                candidate_models.append(m)

        last_error = None
        for model in candidate_models:
            payload = {
                "model": model,
                "messages": messages,
                "temperature": 0.2,
                "max_tokens": 512
            }
            try:
                with httpx.Client(timeout=25.0) as client:
                    resp = client.post(url, headers=headers, json=payload)
                    if resp.status_code == 200:
                        data = resp.json()
                        return data["choices"][0]["message"]["content"]
                    elif resp.status_code in (429, 500, 502, 503, 504):
                        logger.warning(
                            "Groq model '%s' returned HTTP %d: %s; falling back to next candidate model...",
                            model, resp.status_code, resp.text[:120]
                        )
                        last_error = httpx.HTTPStatusError(
                            f"HTTP {resp.status_code}: {resp.text}",
                            request=resp.request,
                            response=resp
                        )
                        time.sleep(0.5)
                        continue
                    else:
                        resp.raise_for_status()
            except httpx.HTTPStatusError as e:
                last_error = e
                if e.response.status_code in (429, 500, 502, 503, 504):
                    continue
                raise
            except Exception as e:
                last_error = e
                logger.warning("Groq call failed with model '%s': %s; trying next candidate...", model, e)
                continue

        if last_error:
            raise last_error
        raise RuntimeError("No Groq candidate models succeeded.")

    def _call_local_llm(
        self,
        query: str,
        evidence: List[FusedEvidence],
        history: Optional[List[Dict[str, str]]],
        unsupported_feedback: Optional[List[str]]
    ) -> str:
        prompt_lines = [
            "You are a repository impact intelligence assistant. Answer the user query using ONLY the provided code evidence.",
            "Do NOT speculate, guess, or invent functions, routes, or relationships that are not in the evidence.",
            "\nEVIDENCE:"
        ]
        for e in evidence:
            prompt_lines.append(f"--- File: {e.file_path} (Lines {e.start_line}-{e.end_line}) ---")
            if e.symbol_name:
                prompt_lines.append(f"Symbol: {e.symbol_type} {e.symbol_name}")
            prompt_lines.append(e.content)
            if e.graph_context:
                prompt_lines.append(f"Graph Relation: {e.graph_context.get('relation_type')} with {e.graph_context.get('node_id')}")

        if unsupported_feedback:
            prompt_lines.append(f"\nWARNING: In the previous attempt, these claims were unsupported: {', '.join(unsupported_feedback)}. Do not make them again.")

        prompt_lines.append(f"\nUSER QUESTION: {query}")
        prompt_lines.append("ANSWER (with file:line citations):")

        full_prompt = "\n".join(prompt_lines)

        with httpx.Client(timeout=30.0) as client:
            resp = client.post(
                self.local_llm_url,
                json={"model": self.model_name, "prompt": full_prompt, "stream": False}
            )
            resp.raise_for_status()
            data = resp.json()
            return data.get("response", data.get("content", ""))

    def _synthesize_grounded_answer(
        self,
        query: str,
        evidence: List[FusedEvidence],
        history: Optional[List[Dict[str, str]]]
    ) -> str:
        """
        Generate a fully grounded explanation directly citing file:line references
        and graph relationships.
        """
        parts = []

        top_chunk = evidence[0]
        parts.append("Based on the repository source code and structural knowledge graph:")

        # Explain primary matching symbol
        if top_chunk.symbol_name:
            parts.append(
                f"- **`{top_chunk.symbol_name}`** ({top_chunk.symbol_type}) is defined in "
                f"`{top_chunk.file_path}` (lines {top_chunk.start_line}–{top_chunk.end_line})."
            )

        # Explain Graph RAG structural relationships
        graph_callers = []
        graph_callees = []
        graph_renders = []
        graph_tests = []

        for e in evidence:
            ctx = e.graph_context
            if ctx:
                rel = ctx.get("relation_type", "")
                direction = ctx.get("direction", "")
                node = ctx.get("node_id", "")
                if direction == "caller" or rel in ("calls", "imports"):
                    graph_callers.append(node)
                elif direction == "dependency":
                    graph_callees.append(node)
                elif rel == "renders":
                    graph_renders.append(node)
                elif rel == "tests" or direction == "test":
                    graph_tests.append(node)

        if graph_callers:
            clean_callers = sorted(list(set(graph_callers)))
            parts.append(f"- **Callers / Invocations**: It is called by {', '.join([f'`{c}`' for c in clean_callers])}.")

        if graph_callees:
            clean_callees = sorted(list(set(graph_callees)))
            parts.append(f"- **Dependencies**: It depends on / calls {', '.join([f'`{c}`' for c in clean_callees])}.")

        if graph_renders:
            clean_renders = sorted(list(set(graph_renders)))
            parts.append(f"- **Component Rendering**: Rendered hierarchically by {', '.join([f'`{r}`' for r in clean_renders])}.")

        if graph_tests:
            clean_tests = sorted(list(set(graph_tests)))
            parts.append(f"- **Connected Tests**: Verified by {', '.join([f'`{t}`' for t in clean_tests])}.")

        # Add code snippet citation
        parts.append(f"\n**Source Implementation Snippet** (`{top_chunk.file_path}:{top_chunk.start_line}`):")
        snippet_lines = top_chunk.content.splitlines()[:6]
        parts.append("```" + (top_chunk.language or "javascript"))
        parts.append("\n".join(snippet_lines))
        parts.append("```")

        return "\n".join(parts)
