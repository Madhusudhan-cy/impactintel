"""Tune HybridRetriever RRF weights strictly on the frozen `tune` split ONLY."""
from pathlib import Path
import json
from tests.run_rag_eval import _build_repo_stack, _score_predictions, _summarize_scores
from app.rag.hybrid import HybridRetriever

root_dir = Path(__file__).resolve().parent.parent.parent
dataset = json.loads((Path(__file__).resolve().parent / "eval_dataset.json").read_text(encoding="utf-8"))
tune_items = [d for d in dataset if d["split"] == "tune" and d["category"] != "negative"]

stacks = {
    "sample": _build_repo_stack(root_dir / "sample-repository", 1),
    "backend": _build_repo_stack(root_dir / "backend", 2),
}

# Candidate weight presets (bm25, graph, vector)
candidates = [
    ("baseline_unweighted", {"impact": (1.0, 1.0, 1.0), "exact": (1.0, 1.0, 1.0), "conceptual": (1.0, 1.0, 1.0)}),
    ("old_sample_tuned", {"impact": (1.0, 2.2, 0.7), "exact": (1.6, 0.9, 1.0), "conceptual": (1.4, 0.6, 1.2)}),
    ("balanced_graph_boost", {"impact": (1.3, 1.4, 0.8), "exact": (1.8, 0.5, 1.0), "conceptual": (1.5, 0.4, 1.1)}),
    ("bm25_anchored_hybrid", {"impact": (1.5, 1.2, 0.8), "exact": (2.0, 0.4, 1.0), "conceptual": (1.6, 0.3, 1.1)}),
    ("light_graph_hybrid", {"impact": (1.6, 0.9, 0.8), "exact": (2.0, 0.3, 1.0), "conceptual": (1.6, 0.2, 1.2)}),
]

for name, w in candidates:
    hyb_s = HybridRetriever(stacks["sample"]["bm25"], stacks["sample"]["graph_rag"], stacks["sample"]["vector"], intent_weights=w)
    hyb_b = HybridRetriever(stacks["backend"]["bm25"], stacks["backend"]["graph_rag"], stacks["backend"]["vector"], intent_weights=w)
    scores = []
    for item in tune_items:
        rid = 1 if item["repo"] == "sample" else 2
        hyb = hyb_s if item["repo"] == "sample" else hyb_b
        preds = [e.file_path for e in hyb.retrieve(item["query"], top_k=5, repository_id=rid)]
        scores.append(_score_predictions(preds, item["expected_files"]))
    s = _summarize_scores(scores)
    print(f"{name:22s} | Hit@5={s['hit_count_str']} ({s['hit@5']:.4f}) | Recall@5={s['recall@5']:.4f} | MRR@5={s['mrr@5']:.4f}")
