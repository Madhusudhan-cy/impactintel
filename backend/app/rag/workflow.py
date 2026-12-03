import hashlib
import re
from pathlib import PurePosixPath
from typing import TypedDict, List, Dict, Any, Optional
from langgraph.graph import StateGraph, END

from app.rag.hybrid import HybridRetriever, FusedEvidence
from app.rag.generator import AnswerGenerator
from app.rag.verifier import EvidenceVerifier, VerificationResult
from app.rag.memory import ConversationManager
from app.rag.tools import build_repository_tools


class RAGWorkflowState(TypedDict):
    query: str
    repository_id: int
    conversation_id: str
    history: List[Dict[str, str]]
    rolling_summary: str
    persistent_memories: List[str]
    resolved_query: str
    identified_entities: List[str]
    graph_retrieval_results: List[Dict[str, Any]]
    bm25_results: List[Dict[str, Any]]
    vector_search_results: List[Dict[str, Any]]
    fused_evidence: List[Dict[str, Any]]
    tools_used: List[str]
    reranked_evidence: List[Dict[str, Any]]
    generated_answer: str
    verification: Dict[str, Any]
    is_verified: bool
    retry_count: int
    unsupported_feedback: List[str]
    final_response: Dict[str, Any]


class ConversationalRAGOrchestrator:
    """
    Coordinates the multi-stage LangGraph workflow for Conversational Repository Intelligence:
        Query Understanding
        ➔ Parallel Hybrid Retrieval (Graph RAG + BM25 + Vector Search)
        ➔ LLM Answer Generation
        ➔ Evidence-Based Claim Verification
        ➔ Bounded Conditional Retry
        ➔ Final Grounded Response
    """

    def __init__(
        self,
        hybrid_retriever: HybridRetriever,
        answer_generator: Optional[AnswerGenerator] = None,
        verifier: Optional[EvidenceVerifier] = None,
        memory_manager: Optional[ConversationManager] = None
    ):
        self.retriever = hybrid_retriever
        self.generator = answer_generator or AnswerGenerator()
        self.verifier = verifier or EvidenceVerifier()
        self.memory = memory_manager or ConversationManager()
        self.graph = self._build_graph()

    def _build_graph(self):
        builder = StateGraph(RAGWorkflowState)

        # 1. Add Nodes
        builder.add_node("query_understanding", self._query_understanding_node)
        builder.add_node("hybrid_retrieval", self._hybrid_retrieval_node)
        builder.add_node("tool_enrichment", self._tool_enrichment_node)
        builder.add_node("generation", self._generation_node)
        builder.add_node("verification", self._verification_node)
        builder.add_node("finish", self._finish_node)

        # 2. Add Edges
        builder.set_entry_point("query_understanding")
        builder.add_edge("query_understanding", "hybrid_retrieval")
        builder.add_edge("hybrid_retrieval", "tool_enrichment")
        builder.add_edge("tool_enrichment", "generation")
        builder.add_edge("generation", "verification")

        # 3. Conditional Retry Edge
        builder.add_conditional_edges(
            "verification",
            self._should_retry_or_finish,
            {
                "retry": "generation",
                "finish": "finish"
            }
        )
        builder.add_edge("finish", END)

        return builder.compile()

    # --- Node Implementations ---

    def _query_understanding_node(self, state: RAGWorkflowState) -> Dict[str, Any]:
        cid = state["conversation_id"]
        raw_query = state["query"]
        mem_ctx = self.memory.get_memory_context(cid, state["repository_id"])

        # Resolve anaphora (e.g. 'what does the first one do?')
        resolved_query = self.memory.resolve_followup_query(raw_query, cid)

        return {
            "resolved_query": resolved_query,
            "history": mem_ctx["short_term_messages"],
            "rolling_summary": mem_ctx["rolling_summary"],
            "persistent_memories": mem_ctx["persistent_memories"],
            "retry_count": 0,
            "unsupported_feedback": []
        }

    def _hybrid_retrieval_node(self, state: RAGWorkflowState) -> Dict[str, Any]:
        query = state["resolved_query"]
        repo_id = state["repository_id"]

        fused_items: List[FusedEvidence] = self.retriever.retrieve(
            query=query,
            top_k=8,
            repository_id=repo_id
        )

        identified = []
        for f in fused_items:
            if f.symbol_name and f.symbol_name not in identified:
                identified.append(f.symbol_name)

        return {
            "fused_evidence": [f.model_dump() for f in fused_items],
            "identified_entities": identified,
            "tools_used": [],
        }

    def _tool_enrichment_node(self, state: RAGWorkflowState) -> Dict[str, Any]:
        """
        Deterministically invoke specialized LangChain @tools when the query asks for
        what-if blast-radius simulation, full-file inspection, symbol graph tracing,
        or PR details, merging verified tool outputs into evidence.
        """
        query = state["resolved_query"]
        q_lower = query.lower()
        repo_id = state["repository_id"]
        existing_evidence = list(state.get("fused_evidence", []))
        existing_ids = {item["chunk_id"] for item in existing_evidence}
        identified = list(state.get("identified_entities", []))
        tools_used: List[str] = []

        graph = getattr(getattr(self.retriever, "graph_rag", None), "graph", None)
        chunks = getattr(getattr(self.retriever, "bm25", None), "chunks", [])
        if not chunks and graph is None:
            return {"tools_used": tools_used}

        toolkit = build_repository_tools(graph=graph, chunks=chunks, repository_id=repo_id)

        def _prepend_evidence(ev_dict: Dict[str, Any]) -> None:
            if ev_dict["chunk_id"] not in existing_ids:
                existing_ids.add(ev_dict["chunk_id"])
                existing_evidence.insert(0, ev_dict)

        # 1. What-if blast-radius simulation ("what happens if I change X", "what breaks if we modify X")
        file_mentions = re.findall(r"[a-zA-Z0-9_./-]+\.[a-zA-Z0-9]+", query)
        is_whatif_impact = any(
            kw in q_lower for kw in ("what happens if", "if i change", "if i modify", "if we change", "what breaks", "blast radius", "impact of changing", "impact of modifying")
        )
        if is_whatif_impact and file_mentions and graph is not None:
            for fm in file_mentions[:2]:
                res = toolkit["simulate_file_blast_radius"].invoke({"file_path": fm})
                if res.get("matched_file"):
                    tools_used.append("simulate_file_blast_radius")
                    digest = hashlib.sha256(f"blast:{res['matched_file']}".encode()).hexdigest()[:10]
                    _prepend_evidence(
                        FusedEvidence(
                            chunk_id=f"tool_blast_{digest}",
                            file_path=res["matched_file"],
                            language="markdown",
                            symbol_name=f"Simulated Blast Radius ({PurePosixPath(res['matched_file']).name})",
                            symbol_type="BlastRadiusTool",
                            start_line=1,
                            end_line=max(1, len(res["summary"].splitlines())),
                            content=res["summary"],
                            rrf_score=0.95,
                            retrieval_sources=["langchain_tool:simulate_file_blast_radius"],
                        ).model_dump()
                    )

        # 2. Full-file inspection when the user explicitly names a file path
        if file_mentions and any(kw in q_lower for kw in ("read", "show", "explain", "what does", "inside", "code in", "contents")):
            for fm in file_mentions[:1]:
                res = toolkit["read_file_chunks"].invoke({"file_path": fm})
                file_chunks = res.get("chunks") or []
                if file_chunks:
                    tools_used.append("read_file_chunks")
                    for fc in file_chunks[:3]:
                        if fc.chunk_id not in existing_ids:
                            existing_ids.add(fc.chunk_id)
                            existing_evidence.append(
                                FusedEvidence(
                                    chunk_id=fc.chunk_id,
                                    file_path=fc.file_path,
                                    language=fc.language,
                                    symbol_name=fc.symbol_name,
                                    symbol_type=fc.symbol_type,
                                    start_line=fc.start_line,
                                    end_line=fc.end_line,
                                    content=fc.content,
                                    rrf_score=0.2,
                                    retrieval_sources=["langchain_tool:read_file_chunks"],
                                ).model_dump()
                            )

        # 3. Symbol graph tracing tool ("who calls X", "callers of X", "dependencies of X")
        if any(kw in q_lower for kw in ("who calls", "callers", "callees", "dependencies", "depends on")) and graph is not None:
            tokens = re.findall(r"[a-zA-Z_][a-zA-Z0-9_]{2,}", query)
            for tok in reversed(tokens):
                if tok.lower() in ("who", "calls", "callers", "callees", "dependencies", "depends", "what", "which", "does", "show", "the", "and"):
                    continue
                res = toolkit["inspect_symbol_graph"].invoke({"symbol_name": tok})
                if res.get("node_id"):
                    tools_used.append("inspect_symbol_graph")
                    digest = hashlib.sha256(f"graph:{res['node_id']}".encode()).hexdigest()[:10]
                    _prepend_evidence(
                        FusedEvidence(
                            chunk_id=f"tool_graph_{digest}",
                            file_path=res["node_id"].split("::")[0],
                            language="markdown",
                            symbol_name=f"Graph Relationships ({tok})",
                            symbol_type="GraphTool",
                            start_line=1,
                            end_line=max(1, len(res["summary"].splitlines())),
                            content=res["summary"],
                            rrf_score=0.9,
                            retrieval_sources=["langchain_tool:inspect_symbol_graph"],
                        ).model_dump()
                    )
                    if tok not in identified:
                        identified.append(tok)
                    break

        return {
            "fused_evidence": existing_evidence[:12],
            "identified_entities": identified,
            "tools_used": tools_used,
        }

    def _generation_node(self, state: RAGWorkflowState) -> Dict[str, Any]:
        fused_objects = [FusedEvidence(**item) for item in state["fused_evidence"]]
        answer = self.generator.generate_answer(
            query=state["resolved_query"],
            evidence=fused_objects,
            history=state["history"],
            unsupported_feedback=state.get("unsupported_feedback"),
            rolling_summary=state.get("rolling_summary", ""),
            persistent_memories=state.get("persistent_memories", []),
        )
        return {"generated_answer": answer}

    def _verification_node(self, state: RAGWorkflowState) -> Dict[str, Any]:
        import inspect
        fused_objects = [FusedEvidence(**item) for item in state["fused_evidence"]]
        graph = getattr(getattr(self.retriever, "graph_rag", None), "graph", None)
        sig = inspect.signature(self.verifier.verify_answer)
        if "graph" in sig.parameters:
            res: VerificationResult = self.verifier.verify_answer(
                answer=state["generated_answer"],
                evidence=fused_objects,
                graph=graph,
            )
        else:
            res = self.verifier.verify_answer(
                answer=state["generated_answer"],
                evidence=fused_objects,
            )

        current_retry = state.get("retry_count", 0)
        new_retry = current_retry if res.is_verified else current_retry + 1

        corrected_ans = res.corrected_answer
        if not res.is_verified and not corrected_ans:
            corrected_ans = (
                f"{state['generated_answer']}\n\n"
                f"> **⚠️ Verification Note**: The following claim(s) could not be verified by repository evidence:\n"
                + "\n".join([f"> - *\"{u}\"*" for u in res.unsupported_claims])
            )

        return {
            "verification": res.model_dump(),
            "is_verified": res.is_verified,
            "retry_count": new_retry,
            "unsupported_feedback": res.unsupported_claims,
            "generated_answer": corrected_ans if corrected_ans else state["generated_answer"]
        }

    def _should_retry_or_finish(self, state: RAGWorkflowState) -> str:
        # Bounded retry: maximum 2 retries to prevent infinite loops
        if state["is_verified"] or state.get("retry_count", 0) >= 2:
            return "finish"
        return "retry"

    def _finish_node(self, state: RAGWorkflowState) -> Dict[str, Any]:
        final_answer = state["generated_answer"]
        cid = state["conversation_id"]

        # Record conversation turn in memory
        self.memory.add_message(cid, "user", state["query"])
        self.memory.add_message(
            cid,
            "assistant",
            final_answer,
            entities=state.get("identified_entities", [])
        )

        mem_ctx = self.memory.get_memory_context(cid, state["repository_id"])
        final_response = {
            "conversation_id": cid,
            "query": state["query"],
            "resolved_query": state["resolved_query"],
            "answer": final_answer,
            "is_verified": state["is_verified"],
            "verification": state["verification"],
            "retrieval_evidence": state["fused_evidence"],
            "identified_entities": state["identified_entities"],
            "tools_used": state.get("tools_used", []),
            "rolling_summary": mem_ctx["rolling_summary"],
            "memory_stats": mem_ctx["stats"],
        }
        return {"final_response": final_response}

    def ask(self, query: str, repository_id: int, conversation_id: Optional[str] = None) -> Dict[str, Any]:
        """Execute the LangGraph workflow and return the verified repository answer."""
        cid = self.memory.get_or_create_conversation(conversation_id, repository_id)
        init_state: RAGWorkflowState = {
            "query": query,
            "repository_id": repository_id,
            "conversation_id": cid,
            "history": [],
            "rolling_summary": "",
            "persistent_memories": [],
            "resolved_query": query,
            "identified_entities": [],
            "graph_retrieval_results": [],
            "bm25_results": [],
            "vector_search_results": [],
            "fused_evidence": [],
            "tools_used": [],
            "reranked_evidence": [],
            "generated_answer": "",
            "verification": {},
            "is_verified": False,
            "retry_count": 0,
            "unsupported_feedback": [],
            "final_response": {}
        }

        output = self.graph.invoke(init_state)
        return output["final_response"]
