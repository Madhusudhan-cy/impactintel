"""
Cross-Encoder Reranker for Hybrid RAG (Step #2).

Reranks the top RRF candidates (typically top 30) using a local ONNX cross-encoder
(`Xenova/ms-marco-MiniLM-L-6-v2` via fastembed) before final top-k truncation.
"""
import math
import os
from typing import Any, Dict, List, Optional

_CROSS_ENCODER_CACHE: Dict[str, Any] = {}


class CrossEncoderReranker:
    """
    Local neural cross-encoder reranker using fastembed TextCrossEncoder.
    Caches the ONNX session at module level and prefers GPU (CUDA/DirectML) when available.
    """

    def __init__(self, model_name: str = "Xenova/ms-marco-MiniLM-L-6-v2"):
        self.model_name = model_name

    def _get_model(self):
        if self.model_name not in _CROSS_ENCODER_CACHE:
            try:
                from fastembed.rerank.cross_encoder import TextCrossEncoder
                import onnxruntime as ort

                avail = ort.get_available_providers()
                providers = [p for p in ("CUDAExecutionProvider", "DmlExecutionProvider") if p in avail]
                if providers:
                    providers.append("CPUExecutionProvider")
                else:
                    providers = None

                try:
                    _CROSS_ENCODER_CACHE[self.model_name] = TextCrossEncoder(
                        model_name=self.model_name, providers=providers, local_files_only=True
                    )
                except Exception:
                    try:
                        _CROSS_ENCODER_CACHE[self.model_name] = TextCrossEncoder(
                            model_name=self.model_name, providers=providers
                        )
                    except Exception:
                        _CROSS_ENCODER_CACHE[self.model_name] = TextCrossEncoder(
                            model_name=self.model_name, local_files_only=True
                        )
            except Exception:
                _CROSS_ENCODER_CACHE[self.model_name] = None
        return _CROSS_ENCODER_CACHE[self.model_name]

    def __call__(self, query: str, candidates: List[Any]) -> List[Any]:
        if not candidates or len(candidates) <= 1:
            return candidates

        model = self._get_model()
        if model is None:
            return candidates

        docs = []
        for item in candidates:
            header = f"File: {item.file_path}"
            if item.symbol_name:
                header += f" | Symbol: {item.symbol_type} {item.symbol_name}"
            docs.append(f"{header}\n{item.content[:1200]}")

        try:
            raw_scores = list(model.rerank(query, docs))
        except Exception:
            return candidates

        if len(raw_scores) != len(candidates):
            return candidates

        # Blend sigmoid-normalized cross-encoder relevance with normalized RRF prior
        max_rrf = max((c.rrf_score for c in candidates), default=1.0) or 1.0
        scored_pairs = []
        for item, ce_logit in zip(candidates, raw_scores):
            ce_prob = 1.0 / (1.0 + math.exp(-max(-20.0, min(20.0, float(ce_logit)))))
            rrf_norm = item.rrf_score / max_rrf
            blended = 0.70 * ce_prob + 0.30 * rrf_norm
            scored_pairs.append((blended, item))

        scored_pairs.sort(key=lambda pair: pair[0], reverse=True)
        reranked = []
        for blended, item in scored_pairs:
            reranked.append(item.model_copy(update={"rrf_score": round(blended, 6)}))
        return reranked


def get_default_reranker() -> Optional[CrossEncoderReranker]:
    """Return default CrossEncoderReranker when fastembed is available (unless disabled via USE_CROSS_ENCODER=0)."""
    if os.environ.get("USE_CROSS_ENCODER", "1").lower() in ("0", "false", "no"):
        return None
    try:
        from fastembed.rerank.cross_encoder import TextCrossEncoder  # noqa: F401
        return CrossEncoderReranker()
    except ImportError:
        return None
