from pathlib import Path
from types import SimpleNamespace

from app.extractors.unified import MultiLanguageExtractor
from app.graph.builder import CodeKnowledgeGraph
from app.rag.chunker import CodeChunk, CodeChunker
from app.rag.bm25 import BM25Retriever
from app.rag.graph_rag import GraphRAGRetriever
from app.rag.hybrid import HybridRetriever
from app.rag.vector_store import DeterministicHashEmbedder, VectorRetriever, cosine_similarity
from app.rag.pr_context import build_pr_context_chunks


def test_code_aware_hash_embedder_matches_camel_case():
    emb = DeterministicHashEmbedder(dim=384)
    v_code = emb.embed_text("export function processPayment(userId, amount) {}")
    v_query = emb.embed_text("process payment user id")
    v_unrelated = emb.embed_text("database migration schema table")
    assert cosine_similarity(v_code, v_query) > cosine_similarity(v_code, v_unrelated)


def test_vector_retriever_reuses_cached_embeddings():
    cached_vec = [1.0] + [0.0] * 383
    chunk = CodeChunk(
        chunk_id="c_cached",
        repository_id=1,
        file_path="src/demo.py",
        language="python",
        symbol_name="demo",
        symbol_type="Function",
        start_line=1,
        end_line=5,
        content="def demo(): pass",
        parent_file="src/demo.py",
        embedding=cached_vec,
    )
    vr = VectorRetriever([chunk], embedder=DeterministicHashEmbedder(dim=384))
    assert vr.embeddings["c_cached"] == cached_vec


def test_graph_rag_basename_and_multihop_traversal():
    repo_root = Path(__file__).resolve().parent.parent.parent / "sample-repository"
    extractor = MultiLanguageExtractor()
    nodes, edges, _ = extractor.extract_repository(repo_root)
    ckg = CodeKnowledgeGraph.from_nodes_and_edges(nodes, edges)
    chunks = CodeChunker(extractor=extractor).chunk_repository(repo_root, repository_id=1)

    graph_rag = GraphRAGRetriever(ckg, chunks=chunks)
    # Match by basename alone (without full path)
    matched = graph_rag.find_entity_nodes("How does paymentService.js work?")
    assert any("paymentService.js" in m for m in matched)

    # 2-hop traversal from database.js::query should reach callers of processPayment (e.g. handlePaymentRequest)
    items = graph_rag.retrieve_subgraph_context("src/database/database.js::query", include_callers=True, include_callees=False, max_hops=2)
    node_ids = {it.node_id for it in items}
    assert "src/services/paymentService.js::processPayment" in node_ids
    assert "src/routes/paymentRoutes.js::handlePaymentRequest" in node_ids


def test_hybrid_deduplication_and_pr_patch_context():
    repo_root = Path(__file__).resolve().parent.parent.parent / "sample-repository"
    extractor = MultiLanguageExtractor()
    nodes, edges, _ = extractor.extract_repository(repo_root)
    ckg = CodeKnowledgeGraph.from_nodes_and_edges(nodes, edges)
    chunks = CodeChunker(extractor=extractor).chunk_repository(repo_root, repository_id=1)

    # Build PR chunk with diff patch summary
    fake_pr = SimpleNamespace(
        pr_number=77,
        pr_title="Add retry on payment",
        status="COMPLETED",
        base_branch="main",
        base_commit_sha="abc123",
        head_commit_sha="def456",
        total_affected=1,
        impact_report=SimpleNamespace(
            changed_files=["src/services/paymentService.js"],
            affected_components=[{
                "file_path": "src/routes/paymentRoutes.js",
                "depth": 1,
                "dependency_path": ["src/services/paymentService.js", "src/routes/paymentRoutes.js"],
                "related_tests": ["tests/payment.test.js"],
                "evidence": [{"line": 5, "statement": "processPayment(req.body)"}],
            }],
            unmapped_files=[],
        ),
    )
    pr_chunks = build_pr_context_chunks(
        1,
        [fake_pr],
        pr_patches={77: [{"filename": "src/services/paymentService.js", "additions": 2, "deletions": 1, "patch": "@@ -1,3 +1,4 @@\n+retryCount = 3"}]},
    )
    assert "Code Diff / Patch Summary" in pr_chunks[0].content
    assert "+retryCount = 3" in pr_chunks[0].content

    all_chunks = chunks + pr_chunks
    hybrid = HybridRetriever(
        BM25Retriever(all_chunks),
        GraphRAGRetriever(ckg, chunks=all_chunks),
        VectorRetriever(all_chunks),
    )
    res = hybrid.retrieve("What changed in processPayment paymentService.js?", top_k=5, repository_id=1)
    assert len(res) > 0
