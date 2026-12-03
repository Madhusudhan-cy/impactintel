from tests.run_rag_eval import run_ablation_benchmark


def test_golden_rag_benchmark_thresholds():
    report = run_ablation_benchmark(top_k=5, split="held_out")
    full = report["modes"]["full_hybrid"]["overall"]
    bm25 = report["modes"]["bm25_only"]["overall"]
    neg = report["negative_verifier_eval"]

    # Held-out minimum floors (48 retrieval + 6 negative questions across 2 repos)
    # With BAAI/bge-small-en-v1.5 neural embeddings + Xenova/ms-marco-MiniLM-L-6-v2 cross-encoder
    assert full["hit@5"] >= 0.80
    assert full["recall@5"] >= 0.75
    assert full["mrr@5"] >= 0.75
    assert full["hit@5"] >= bm25["hit@5"]
    assert full["recall@5"] >= bm25["recall@5"]
    assert neg["pass_rate"] >= 1.0
