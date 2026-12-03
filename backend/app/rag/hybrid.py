from typing import List, Dict, Any, Optional, Set, Tuple, Callable
from pydantic import BaseModel, Field

from app.rag.chunker import CodeChunk
from app.rag.bm25 import BM25Retriever
from app.rag.graph_rag import GraphRAGRetriever, GraphContextItem
from app.rag.reranker import get_default_reranker


class FusedEvidence(BaseModel):
    """
    Combined evidence record produced by Reciprocal Rank Fusion (RRF)
    across Graph RAG, BM25, and Vector search.
    """
    chunk_id: str
    file_path: str
    language: str = "javascript"
    symbol_name: Optional[str] = None
    symbol_type: str = "File"
    start_line: int
    end_line: int
    content: str
    rrf_score: float
    retrieval_sources: List[str] = Field(default_factory=list)  # ["graph_rag", "bm25", "vector"]
    graph_context: Optional[Dict[str, Any]] = None


class HybridRetriever:
    """
    Coordinates multi-modal code retrieval combining:
        1. Graph RAG (structural callers, callees, renders, and tests)
        2. BM25 (exact keyword & identifier search)
        3. Vector Search (semantic similarity, when enabled)
    Fuses results using Reciprocal Rank Fusion (RRF).
    """

    def __init__(
        self,
        bm25_retriever: BM25Retriever,
        graph_rag_retriever: GraphRAGRetriever,
        vector_retriever: Optional[Any] = None,
        reranker: Optional[Callable[[str, List[FusedEvidence]], List[FusedEvidence]]] = None,
        rrf_k: int = 60,
        intent_weights: Optional[Dict[str, Tuple[float, float, float]]] = None,
        use_default_reranker: bool = True,
    ):
        self.bm25 = bm25_retriever
        self.graph_rag = graph_rag_retriever
        self.vector = vector_retriever
        self.reranker = reranker if reranker is not None else (get_default_reranker() if use_default_reranker else None)
        self.rrf_k = rrf_k
        self.intent_weights = intent_weights or {
            "impact": (1.3, 1.4, 0.8),
            "exact": (1.8, 0.5, 1.0),
            "conceptual": (1.5, 0.4, 1.1),
        }

    def retrieve(
        self,
        query: str,
        top_k: int = 5,
        repository_id: Optional[int] = None
    ) -> List[FusedEvidence]:
        """
        Execute parallel hybrid retrieval across Graph RAG, BM25, and Vector search,
        then fuse rankings using Reciprocal Rank Fusion (RRF).
        """
        # 1. BM25 Keyword Search
        bm25_results: List[Tuple[CodeChunk, float]] = self.bm25.retrieve(
            query=query,
            top_k=top_k * 2,
            repository_id=repository_id
        )

        # 2. Graph RAG Structural Search
        graph_items: List[GraphContextItem] = self.graph_rag.retrieve(query=query)

        # 3. Vector Similarity Search (if configured)
        vector_results: List[Tuple[CodeChunk, float]] = []
        if self.vector:
            try:
                vector_results = self.vector.retrieve(query=query, top_k=top_k * 2, repository_id=repository_id)
            except Exception:
                vector_results = []

        # RRF Scoring Map: chunk_id -> dict
        chunk_map: Dict[str, CodeChunk] = {}
        source_map: Dict[str, Set[str]] = {}
        rrf_scores: Dict[str, float] = {}
        graph_meta: Dict[str, Dict[str, Any]] = {}

        # Determine query intent weights for Weighted Reciprocal Rank Fusion (RRF)
        import re as _re
        from app.rag.bm25 import tokenize_code
        q_lower = query.lower()
        query_tokens = set(tokenize_code(q_lower))

        impact_cues = {
            "break", "breaks", "affect", "affected", "impact", "impacted", "blast",
            "radius", "depend", "depends", "dependent", "dependents", "caller",
            "callers", "calls", "callee", "callees", "renders", "circular",
            "test", "tests", "cover", "imported", "imports", "change", "modify", "modified"
        }
        is_impact_intent = bool(impact_cues.intersection(query_tokens)) or "what breaks" in q_lower
        has_exact_symbol = bool(_re.search(r"[a-z][A-Z]|_[a-zA-Z]|\.[a-z]{1,4}\b", query))

        if is_impact_intent:
            w_bm25, w_graph, w_vector = self.intent_weights.get("impact", (1.3, 1.4, 0.8))
        elif has_exact_symbol:
            w_bm25, w_graph, w_vector = self.intent_weights.get("exact", (1.8, 0.5, 1.0))
        else:
            w_bm25, w_graph, w_vector = self.intent_weights.get("conceptual", (1.5, 0.4, 1.1))

        # Fuse BM25 ranks
        for rank, (chunk, _) in enumerate(bm25_results, 1):
            cid = chunk.chunk_id
            chunk_map[cid] = chunk
            source_map.setdefault(cid, set()).add("bm25")
            rrf_scores[cid] = rrf_scores.get(cid, 0.0) + w_bm25 / (self.rrf_k + rank)

        # Fuse Graph RAG ranks (including file-level fallback if symbol chunk is absent)
        all_corpus_chunks = getattr(self.bm25, "chunks", [])
        for rank, g_item in enumerate(graph_items, 1):
            target_chunk = g_item.chunk
            if not target_chunk and g_item.file_path:
                target_chunk = next(
                    (
                        c for c in all_corpus_chunks
                        if (repository_id is None or c.repository_id == repository_id)
                        and c.file_path == g_item.file_path
                    ),
                    None
                )
            if target_chunk:
                cid = target_chunk.chunk_id
                chunk_map[cid] = target_chunk
                source_map.setdefault(cid, set()).add("graph_rag")
                rrf_scores[cid] = rrf_scores.get(cid, 0.0) + w_graph / (self.rrf_k + rank)
                graph_meta[cid] = g_item.to_dict()

        # Fuse Vector Search ranks
        for rank, (chunk, _) in enumerate(vector_results, 1):
            cid = chunk.chunk_id
            chunk_map[cid] = chunk
            source_map.setdefault(cid, set()).add("vector")
            rrf_scores[cid] = rrf_scores.get(cid, 0.0) + w_vector / (self.rrf_k + rank)

        # 1. Definition Intent: Prioritize exact symbol definition chunk over call sites/tests
        is_def_query = bool({"defined", "definition", "where", "declare", "declaration"}.intersection(query_tokens))
        if is_def_query:
            for cid, chunk in chunk_map.items():
                if chunk.symbol_name and chunk.symbol_name.lower() in query_tokens and chunk.symbol_type != "File":
                    rrf_scores[cid] = rrf_scores.get(cid, 0.0) + 0.1

        # 2. API Route Intent: Prioritize route declaration files and handlers
        is_route_query = bool({"route", "routes", "api", "endpoint", "post", "get", "put", "delete"}.intersection(query_tokens))
        if is_route_query:
            for cid, chunk in chunk_map.items():
                if "route" in chunk.file_path.lower() or chunk.symbol_type == "ApiRoute":
                    rrf_scores[cid] = rrf_scores.get(cid, 0.0) + 0.05

        # 3. Pull Request Intent: Boost PR chunks and pull in code chunks for files touched/affected by the PR
        pr_num_matches = _re.findall(r"(?:pr\s*#?|pull\s*request\s*#?|#)(\d+)", q_lower)
        is_pr_query = bool(pr_num_matches) or bool(
            {"pr", "prs", "pull", "blast", "radius", "affected", "impact", "impacted", "changed"}.intersection(query_tokens)
        )
        if is_pr_query:
            for c in all_corpus_chunks:
                if repository_id is not None and c.repository_id != repository_id:
                    continue
                if c.symbol_type == "PullRequest":
                    cid = c.chunk_id
                    chunk_map[cid] = c
                    source_map.setdefault(cid, set()).add("pr_context")
                    boost = 0.25
                    if pr_num_matches and any(f"PR #{n}" == c.file_path for n in pr_num_matches):
                        boost = 0.6
                    rrf_scores[cid] = rrf_scores.get(cid, 0.0) + boost

                    # Also pull in actual source code chunks for the files changed/affected by this PR
                    # so the LLM can cite exact code lines alongside the PR impact report.
                    if c.imports:
                        pr_files = set(c.imports)
                        added_code = 0
                        for code_c in all_corpus_chunks:
                            if repository_id is not None and code_c.repository_id != repository_id:
                                continue
                            if code_c.symbol_type not in ("PullRequest", "RepositoryOverview") and code_c.file_path in pr_files:
                                ccid = code_c.chunk_id
                                chunk_map[ccid] = code_c
                                source_map.setdefault(ccid, set()).add("pr_cited_code")
                                rrf_scores[ccid] = rrf_scores.get(ccid, 0.0) + (0.15 if code_c.symbol_type != "File" else 0.08)
                                added_code += 1
                                if added_code >= 6:
                                    break

        # 4. Broad Codebase Overview Intent: Include repository overview chunk for architecture/file-list questions
        is_overview_query = bool(
            {"overview", "architecture", "structure", "summarize", "summary", "codebase", "project", "files", "all", "everything", "repo", "repository"}.intersection(query_tokens)
        )
        if is_overview_query or not rrf_scores:
            for c in all_corpus_chunks:
                if repository_id is not None and c.repository_id != repository_id:
                    continue
                if c.symbol_type == "RepositoryOverview":
                    cid = c.chunk_id
                    chunk_map[cid] = c
                    source_map.setdefault(cid, set()).add("repo_overview")
                    rrf_scores[cid] = rrf_scores.get(cid, 0.0) + 0.18
                    break

        # Sort chunks by fused RRF score
        effective_top_k = max(top_k, 12) if is_pr_query else top_k
        sorted_chunk_ids = sorted(rrf_scores.keys(), key=lambda cid: rrf_scores[cid], reverse=True)

        # Lightweight code-aware rerank + optional cross-encoder rerank over top-30 RRF pool
        from pathlib import PurePosixPath
        pool_limit = max(30, effective_top_k * 4) if self.reranker else effective_top_k * 2
        candidates: List[FusedEvidence] = []
        for cid in sorted_chunk_ids[:pool_limit]:
            c = chunk_map[cid]
            score = rrf_scores[cid]
            # Exact basename or symbol token boost
            sym_lower = (c.symbol_name or "").lower()
            base_lower = PurePosixPath(c.file_path).name.lower()
            if sym_lower and sym_lower in query_tokens and c.symbol_type != "File":
                score += 0.04
            if base_lower and base_lower in query.lower():
                score += 0.03

            candidates.append(
                FusedEvidence(
                    chunk_id=c.chunk_id,
                    file_path=c.file_path,
                    language=c.language,
                    symbol_name=c.symbol_name,
                    symbol_type=c.symbol_type,
                    start_line=c.start_line,
                    end_line=c.end_line,
                    content=c.content,
                    rrf_score=round(score, 6),
                    retrieval_sources=sorted(list(source_map.get(cid, []))),
                    graph_context=graph_meta.get(cid)
                )
            )

        candidates.sort(key=lambda x: x.rrf_score, reverse=True)

        # Cross-encoder reranking stage over top-30 RRF candidates before final deduplication
        if self.reranker:
            try:
                candidates = self.reranker(query, candidates)
            except Exception:
                pass

        # Deduplicate redundant File overview chunks when a specific symbol chunk from the same file
        # already covers the top results and we have enough diverse candidates
        symbol_files_present = {
            item.file_path for item in candidates[:effective_top_k]
            if item.symbol_type not in ("File", "PullRequest", "RepositoryOverview")
        }
        deduped: List[FusedEvidence] = []
        skipped_redundant: List[FusedEvidence] = []
        for item in candidates:
            if (
                item.symbol_type == "File"
                and item.file_path in symbol_files_present
                and not item.graph_context
                and len(candidates) > effective_top_k
            ):
                skipped_redundant.append(item)
                continue
            deduped.append(item)
            if len(deduped) >= effective_top_k:
                break

        if len(deduped) < effective_top_k:
            deduped.extend(skipped_redundant[: effective_top_k - len(deduped)])

        return deduped[:effective_top_k]
