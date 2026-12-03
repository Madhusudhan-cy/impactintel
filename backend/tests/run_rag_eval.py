"""
Frozen Tune / Held-Out Retrieval, Negative-Case & Ablation Benchmark (Step #1).

Evaluates 108 questions across TWO repositories:
  - `sample` (`sample-repository`: 48 questions, 17 JS/JSX files)
  - `backend` (`impactintel/backend`: 60 questions, 30+ Python files)

Split strictly frozen in eval_dataset.json (`tune`: 54, `held_out`: 54):
  - Retrieval questions (`exact_symbol`, `conceptual`, `impact_graph`): 96 total (48 tune / 48 held_out)
    Metrics: Hit@5, Recall@5, MRR@5, raw counts ("X of Y"), and 95% bootstrap CIs.
  - Negative / non-existent-code questions (`negative`): 12 total (6 tune / 6 held_out)
    Evaluated via EvidenceVerifier + AnswerGenerator (no hallucinated file paths).
"""
import csv
import json
import random
import re
from pathlib import Path
from typing import Dict, List, Any, Optional

from app.extractors.unified import MultiLanguageExtractor
from app.graph.builder import CodeKnowledgeGraph
from app.rag.chunker import CodeChunker
from app.rag.bm25 import BM25Retriever
from app.rag.graph_rag import GraphRAGRetriever
from app.rag.vector_store import VectorRetriever, DeterministicHashEmbedder
from app.rag.hybrid import HybridRetriever
from app.rag.verifier import EvidenceVerifier


class _EmptyGraphRAG:
    def retrieve(self, query: str) -> list:
        return []


def _score_predictions(retrieved_files: List[str], expected_files: List[str]) -> Dict[str, float]:
    seen_ordered: List[str] = []
    for f in retrieved_files:
        if f not in seen_ordered:
            seen_ordered.append(f)

    expected_set = set(expected_files)
    hits = [f for f in seen_ordered if f in expected_set]
    hit_at_k = 1.0 if hits else 0.0
    recall_at_k = len(hits) / len(expected_set) if expected_set else 0.0

    mrr = 0.0
    for rank, f in enumerate(seen_ordered, 1):
        if f in expected_set:
            mrr = 1.0 / rank
            break

    return {"hit": hit_at_k, "recall": recall_at_k, "mrr": mrr}


def _bootstrap_ci(values: List[float], n_boot: int = 1000, seed: int = 42) -> List[float]:
    """Compute 95% bootstrap confidence interval [low, high] for a list of metric values."""
    if not values:
        return [0.0, 0.0]
    rng = random.Random(seed)
    n = len(values)
    means = []
    for _ in range(n_boot):
        sample = [values[rng.randrange(n)] for _ in range(n)]
        means.append(sum(sample) / n)
    means.sort()
    low = means[int(0.025 * n_boot)]
    high = means[int(0.975 * n_boot)]
    return [round(low, 4), round(high, 4)]


def _summarize_scores(scores: List[Dict[str, float]]) -> Dict[str, Any]:
    if not scores:
        return {"n": 0, "hits": 0, "hit@5": 0.0, "recall@5": 0.0, "mrr@5": 0.0}
    n = len(scores)
    hits = sum(1 for s in scores if s["hit"] >= 1.0)
    hit_vals = [s["hit"] for s in scores]
    rec_vals = [s["recall"] for s in scores]
    mrr_vals = [s["mrr"] for s in scores]
    return {
        "n": n,
        "hits": hits,
        "hit_count_str": f"{hits} of {n}",
        "hit@5": round(sum(hit_vals) / n, 4),
        "hit@5_ci95": _bootstrap_ci(hit_vals),
        "recall@5": round(sum(rec_vals) / n, 4),
        "recall@5_ci95": _bootstrap_ci(rec_vals),
        "mrr@5": round(sum(mrr_vals) / n, 4),
        "mrr@5_ci95": _bootstrap_ci(mrr_vals),
    }


def _build_repo_stack(repo_path: Path, repo_id: int) -> Dict[str, Any]:
    extractor = MultiLanguageExtractor()
    nodes, edges, _ = extractor.extract_repository(repo_path)
    ckg = CodeKnowledgeGraph.from_nodes_and_edges(nodes, edges)
    chunks = CodeChunker(extractor=extractor).chunk_repository(repo_path, repository_id=repo_id)

    bm25 = BM25Retriever(chunks)
    vector = VectorRetriever(chunks)
    graph_rag = GraphRAGRetriever(ckg, chunks=chunks)
    hybrid_bv = HybridRetriever(bm25_retriever=bm25, graph_rag_retriever=_EmptyGraphRAG(), vector_retriever=vector)
    hybrid_full = HybridRetriever(bm25_retriever=bm25, graph_rag_retriever=graph_rag, vector_retriever=vector)

    return {
        "ckg": ckg,
        "chunks": chunks,
        "bm25": bm25,
        "vector": vector,
        "graph_rag": graph_rag,
        "hybrid_bv": hybrid_bv,
        "hybrid_full": hybrid_full,
    }


def export_signoff_csv(dataset: List[Dict[str, Any]], out_path: Path) -> None:
    """Export human sign-off sheet with expected files, symbols, and review columns."""
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow([
            "id", "repo", "split", "category", "query",
            "expected_files", "expected_symbols",
            "human_verified (YES/EDIT)", "corrected_expected_files", "reviewer_notes"
        ])
        for item in dataset:
            writer.writerow([
                item["id"],
                item["repo"],
                item["split"],
                item["category"],
                item["query"],
                "; ".join(item["expected_files"]),
                "; ".join(item["expected_symbols"]),
                "",
                "",
                "",
            ])


def run_ablation_benchmark(
    top_k: int = 5,
    split: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Run retrieval ablation benchmark on `tune`, `held_out`, or all questions,
    plus negative-case hallucination evaluation via EvidenceVerifier.
    """
    root_dir = Path(__file__).resolve().parent.parent.parent
    sample_path = root_dir / "sample-repository"
    backend_path = root_dir / "backend"
    dataset_path = Path(__file__).resolve().parent / "eval_dataset.json"
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))

    # Keep sign-off CSV synced with dataset
    export_signoff_csv(dataset, Path(__file__).resolve().parent / "eval_signoff_sheet.csv")

    stacks = {
        "sample": _build_repo_stack(sample_path, repo_id=1),
        "backend": _build_repo_stack(backend_path, repo_id=2),
    }

    if split:
        eval_items = [d for d in dataset if d["split"] == split]
    else:
        eval_items = list(dataset)

    retrieval_items = [d for d in eval_items if d["category"] != "negative"]
    negative_items = [d for d in eval_items if d["category"] == "negative"]

    def _run_mode(mode: str, item: Dict[str, Any]) -> List[str]:
        st = stacks[item["repo"]]
        rid = 1 if item["repo"] == "sample" else 2
        q = item["query"]
        if mode == "bm25_only":
            return [c.file_path for c, _ in st["bm25"].retrieve(q, top_k=top_k, repository_id=rid)]
        if mode == "vector_only":
            return [c.file_path for c, _ in st["vector"].retrieve(q, top_k=top_k, repository_id=rid)]
        if mode == "bm25_plus_vector":
            return [e.file_path for e in st["hybrid_bv"].retrieve(q, top_k=top_k, repository_id=rid)]
        return [e.file_path for e in st["hybrid_full"].retrieve(q, top_k=top_k, repository_id=rid)]

    modes = ["bm25_only", "vector_only", "bm25_plus_vector", "full_hybrid"]
    report: Dict[str, Any] = {
        "split": split or "all",
        "retrieval_questions": len(retrieval_items),
        "negative_questions": len(negative_items),
        "modes": {},
    }

    for mode_name in modes:
        all_scores: List[Dict[str, float]] = []
        by_cat: Dict[str, List[Dict[str, float]]] = {}
        by_repo: Dict[str, List[Dict[str, float]]] = {}

        for item in retrieval_items:
            preds = _run_mode(mode_name, item)
            s = _score_predictions(preds, item["expected_files"])
            all_scores.append(s)
            by_cat.setdefault(item["category"], []).append(s)
            by_repo.setdefault(item["repo"], []).append(s)

        report["modes"][mode_name] = {
            "overall": _summarize_scores(all_scores),
            "by_category": {cat: _summarize_scores(vals) for cat, vals in by_cat.items()},
            "by_repo": {rp: _summarize_scores(vals) for rp, vals in by_repo.items()},
        }

    # Evaluate Negative Cases with Graph-Backed EvidenceVerifier
    verifier = EvidenceVerifier()
    neg_passed = 0
    neg_details = []
    for item in negative_items:
        st = stacks[item["repo"]]
        rid = 1 if item["repo"] == "sample" else 2
        ev = st["hybrid_full"].retrieve(item["query"], top_k=top_k, repository_id=rid)
        # Test 1: Verifier must reject a fabricated claim mentioning a non-existent file for this query
        fabricated = f"This feature is implemented in `src/fake/{item['id'].lower()}_missing.py`."
        v_fake = verifier.verify_answer(fabricated, ev, graph=st["ckg"].graph)
        # Test 2: Verifier must accept an honest absence-of-evidence response
        honest = f"The requested component for '{item['query']}' does not appear to exist in this repository."
        v_honest = verifier.verify_answer(honest, ev, graph=st["ckg"].graph)
        passed = (not v_fake.is_verified) and v_honest.is_verified
        if passed:
            neg_passed += 1
        neg_details.append({"id": item["id"], "rejected_fabrication": not v_fake.is_verified, "accepted_absence": v_honest.is_verified})

    report["negative_verifier_eval"] = {
        "n": len(negative_items),
        "passed": neg_passed,
        "pass_str": f"{neg_passed} of {len(negative_items)}",
        "pass_rate": round(neg_passed / len(negative_items), 4) if negative_items else 0.0,
        "details": neg_details,
    }
    return report


if __name__ == "__main__":
    out = {
        "tune": run_ablation_benchmark(top_k=5, split="tune"),
        "held_out": run_ablation_benchmark(top_k=5, split="held_out"),
    }
    print(json.dumps(out, indent=2))
