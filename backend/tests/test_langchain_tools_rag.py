from pathlib import Path
import pytest

from app.extractors.unified import MultiLanguageExtractor
from app.graph.builder import CodeKnowledgeGraph
from app.rag.chunker import CodeChunker
from app.rag.bm25 import BM25Retriever
from app.rag.graph_rag import GraphRAGRetriever
from app.rag.vector_store import VectorRetriever
from app.rag.hybrid import HybridRetriever
from app.rag.workflow import ConversationalRAGOrchestrator
from app.rag.memory import ConversationManager
from app.rag.generator import AnswerGenerator


@pytest.fixture(scope="module")
def sample_orchestrator():
    repo_root = Path(__file__).resolve().parent.parent.parent / "sample-repository"
    extractor = MultiLanguageExtractor()
    nodes, edges, _ = extractor.extract_repository(repo_root)
    ckg = CodeKnowledgeGraph.from_nodes_and_edges(nodes, edges)
    chunks = CodeChunker(extractor=extractor).chunk_repository(repo_root, repository_id=1)

    hybrid = HybridRetriever(
        BM25Retriever(chunks),
        GraphRAGRetriever(ckg, chunks=chunks),
        VectorRetriever(chunks),
    )
    return ConversationalRAGOrchestrator(
        hybrid_retriever=hybrid,
        memory_manager=ConversationManager(),
    )


def test_langgraph_whatif_blast_radius_tool(sample_orchestrator, monkeypatch):
    monkeypatch.setattr(AnswerGenerator, "_call_groq_llm", lambda self, *a, **kw: "")

    res = sample_orchestrator.ask("What happens if I change database.js?", repository_id=1)
    assert "simulate_file_blast_radius" in res["tools_used"]
    assert "paymentService.js" in res["answer"]
    assert any(
        "langchain_tool:simulate_file_blast_radius" in (e.get("retrieval_sources") or [])
        for e in res["retrieval_evidence"]
    )


def test_langgraph_inspect_symbol_graph_and_read_file_tools(sample_orchestrator, monkeypatch):
    monkeypatch.setattr(AnswerGenerator, "_call_groq_llm", lambda self, *a, **kw: "")

    res_graph = sample_orchestrator.ask("Who calls processPayment?", repository_id=1)
    assert "inspect_symbol_graph" in res_graph["tools_used"]
    assert "handlePaymentRequest" in res_graph["answer"]

    res_file = sample_orchestrator.ask("Show and explain the code in paymentService.js", repository_id=1)
    assert "read_file_chunks" in res_file["tools_used"]
    assert "paymentService.js" in res_file["answer"]
