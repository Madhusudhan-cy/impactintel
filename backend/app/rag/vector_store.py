import math
import hashlib
import os
from abc import ABC, abstractmethod
from typing import List, Tuple, Optional, Dict, Any
import numpy as np
from sqlalchemy.orm import Session

from app.db.models import CodeChunkRecord, HAS_PGVECTOR
from app.rag.chunker import CodeChunk, format_contextual_chunk_text


class BaseEmbedder(ABC):
    @abstractmethod
    def embed_text(self, text: str) -> List[float]:
        """Embed a single text string."""
        pass

    @property
    @abstractmethod
    def model_name(self) -> str:
        pass

    @property
    @abstractmethod
    def dimension(self) -> int:
        pass


class DeterministicHashEmbedder(BaseEmbedder):
    """
    Lightweight deterministic local embedding generator for code & text (Option A).
    Produces a normalized 384-dimensional vector based on sub-token frequency and hashing.
    Runs locally with zero external network access, preserving repository privacy.
    """
    def __init__(self, dim: int = 384):
        self._dim = dim
        self._name = f"deterministic-hash-{dim}"

    @property
    def model_name(self) -> str:
        return self._name

    @property
    def dimension(self) -> int:
        return self._dim

    def embed_text(self, text: str) -> List[float]:
        from app.rag.bm25 import tokenize_code
        tokens = tokenize_code(text)
        if not tokens:
            tokens = text.lower().split()
        if not tokens:
            return [0.0] * self._dim

        vec = np.zeros(self._dim, dtype=np.float32)
        for tok in tokens:
            h = int(hashlib.md5(tok.encode("utf-8")).hexdigest(), 16)
            idx = h % self._dim
            weight = 1.0 + (len(tok) / 10.0)
            vec[idx] += weight

        norm = np.linalg.norm(vec)
        if norm > 0:
            vec = vec / norm
        return vec.tolist()


class SentenceTransformerEmbedder(BaseEmbedder):
    """
    Local neural embedding engine using sentence-transformers (Option B).
    Supports models such as BAAI/bge-small-en-v1.5 and sentence-transformers/all-MiniLM-L6-v2.
    Generates high-dimensional semantic code/text embeddings locally with pgvector compatibility.
    Falls back gracefully to DeterministicHashEmbedder if sentence_transformers is not installed.
    """
    def __init__(self, model_name_or_path: str = "sentence-transformers/all-MiniLM-L6-v2", dim: int = 384):
        self._name = model_name_or_path
        self._dim = dim
        self._model = None
        self._load_attempted = False

    def _ensure_loaded(self):
        if not self._load_attempted:
            self._load_attempted = True
            try:
                from sentence_transformers import SentenceTransformer
                self._model = SentenceTransformer(self._name)
            except Exception:
                self._model = None

    @property
    def model_name(self) -> str:
        return self._name

    @property
    def dimension(self) -> int:
        return self._dim

    def embed_text(self, text: str) -> List[float]:
        self._ensure_loaded()
        if self._model is not None:
            embedding = self._model.encode(text, normalize_embeddings=True)
            return embedding.tolist()
        # Fallback to zero-dependency local embedding if library/weights not yet downloaded
        return DeterministicHashEmbedder(dim=self._dim).embed_text(text)


_FASTEMBED_CACHE: Dict[str, Any] = {}


class FastEmbedEmbedder(BaseEmbedder):
    """
    Local neural embedding engine using fastembed (ONNX Runtime, 384-d).
    Defaults to BAAI/bge-small-en-v1.5 for fast, zero-API-key semantic code & text retrieval.
    """
    def __init__(self, model_name_or_path: str = "BAAI/bge-small-en-v1.5", dim: int = 384):
        self._name = model_name_or_path
        self._dim = dim

    def _get_model(self):
        if self._name not in _FASTEMBED_CACHE:
            try:
                from fastembed import TextEmbedding
                import onnxruntime as ort
                avail = ort.get_available_providers()
                providers = [p for p in ("CUDAExecutionProvider", "DmlExecutionProvider") if p in avail]
                if providers:
                    providers.append("CPUExecutionProvider")
                else:
                    providers = None
                try:
                    _FASTEMBED_CACHE[self._name] = TextEmbedding(
                        model_name=self._name, providers=providers, local_files_only=True
                    )
                except Exception:
                    try:
                        _FASTEMBED_CACHE[self._name] = TextEmbedding(
                            model_name=self._name, providers=providers
                        )
                    except Exception:
                        _FASTEMBED_CACHE[self._name] = TextEmbedding(
                            model_name=self._name, local_files_only=True
                        )
            except Exception:
                _FASTEMBED_CACHE[self._name] = None
        return _FASTEMBED_CACHE[self._name]

    @property
    def model_name(self) -> str:
        return self._name

    @property
    def dimension(self) -> int:
        return self._dim

    def embed_texts(self, texts: List[str]) -> List[List[float]]:
        if not texts:
            return []
        model = self._get_model()
        if model is not None:
            return [vec.tolist() for vec in model.embed(texts)]
        fallback = DeterministicHashEmbedder(dim=self._dim)
        return [fallback.embed_text(t) for t in texts]

    def embed_text(self, text: str) -> List[float]:
        return self.embed_texts([text])[0]


def get_default_embedder() -> BaseEmbedder:
    """
    Pluggable local embedding resolver:
    Uses FastEmbedEmbedder (BAAI/bge-small-en-v1.5) by default when fastembed is installed,
    falling back to SentenceTransformerEmbedder or DeterministicHashEmbedder.
    Set USE_HASH_EMBEDDER=1 for offline/hash-only mode.
    """
    if os.environ.get("USE_HASH_EMBEDDER", "").lower() in ("1", "true", "yes"):
        return DeterministicHashEmbedder()
    try:
        import fastembed  # noqa: F401
        return FastEmbedEmbedder()
    except ImportError:
        pass
    try:
        import sentence_transformers  # noqa: F401
        return SentenceTransformerEmbedder()
    except ImportError:
        return DeterministicHashEmbedder()


def compute_dense_embedding(text: str, dim: int = 384) -> List[float]:
    """Compatibility wrapper for deterministic 384-d dense embedding."""
    return DeterministicHashEmbedder(dim=dim).embed_text(text)


def cosine_similarity(v1: List[float], v2: List[float]) -> float:
    """Compute cosine similarity between two vector lists."""
    dot = sum(a * b for a, b in zip(v1, v2))
    norm1 = math.sqrt(sum(a * a for a in v1))
    norm2 = math.sqrt(sum(b * b for b in v2))
    if norm1 == 0 or norm2 == 0:
        return 0.0
    return float(dot / (norm1 * norm2))


class VectorRetriever:
    """
    Local Vector Search engine using pgvector-compatible normalized embeddings.
    Operates strictly within repository boundaries to prevent data leakage.
    Handles model/version checks to avoid mixing incompatible embedding dimensions.
    """

    def __init__(
        self,
        chunks: Optional[List[CodeChunk]] = None,
        embedder: Optional[BaseEmbedder] = None,
        dim: int = 384
    ):
        self.embedder = embedder or get_default_embedder()
        self.dim = self.embedder.dimension
        self.model_name = self.embedder.model_name
        self.chunks: List[CodeChunk] = []
        self.embeddings: Dict[str, List[float]] = {}
        self._matrix: Optional[np.ndarray] = None
        if chunks:
            self.index_chunks(chunks)

    def index_chunks(self, chunks: List[CodeChunk]) -> None:
        """Store or compute embeddings for CodeChunk instances, reusing cached vectors when model & dim match."""
        self.chunks = list(chunks)
        missing_chunks: List[CodeChunk] = []
        for chunk in self.chunks:
            model_ok = (chunk.embedding_model is None) or (chunk.embedding_model == self.model_name)
            if model_ok and chunk.embedding is not None and len(chunk.embedding) == self.dim:
                self.embeddings[chunk.chunk_id] = [float(x) for x in chunk.embedding]
            else:
                missing_chunks.append(chunk)

        if missing_chunks:
            texts = [format_contextual_chunk_text(c) for c in missing_chunks]
            if hasattr(self.embedder, "embed_texts"):
                vectors = self.embedder.embed_texts(texts)
            else:
                vectors = [self.embedder.embed_text(t) for t in texts]
            for chunk, vec in zip(missing_chunks, vectors):
                self.embeddings[chunk.chunk_id] = vec
                chunk.embedding = vec
                chunk.embedding_model = self.model_name

        # Precompute L2-normalized numpy matrix for fast vectorized cosine similarity
        if self.chunks:
            mat = np.array(
                [self.embeddings.get(c.chunk_id, [0.0] * self.dim) for c in self.chunks],
                dtype=np.float32,
            )
            norms = np.linalg.norm(mat, axis=1, keepdims=True)
            norms[norms == 0] = 1.0
            self._matrix = mat / norms
        else:
            self._matrix = None

    def retrieve(
        self,
        query: str,
        top_k: int = 5,
        repository_id: Optional[int] = None
    ) -> List[Tuple[CodeChunk, float]]:
        """
        Retrieve code chunks most semantically similar to query vector.
        Strictly enforces repository_id scoping.
        """
        if not self.chunks or not self.embeddings:
            return []

        query_vec = np.array(self.embedder.embed_text(query), dtype=np.float32)
        q_norm = np.linalg.norm(query_vec)
        if q_norm == 0:
            return []
        query_vec = query_vec / q_norm

        if self._matrix is not None and len(self._matrix) == len(self.chunks):
            sims = self._matrix @ query_vec
            scored: List[Tuple[CodeChunk, float]] = []
            for idx, sim in enumerate(sims.tolist()):
                if sim <= 0.0:
                    continue
                chunk = self.chunks[idx]
                if repository_id is not None and chunk.repository_id != repository_id:
                    continue
                scored.append((chunk, float(sim)))
            scored.sort(key=lambda x: x[1], reverse=True)
            return scored[:top_k]

        scored_fallback: List[Tuple[CodeChunk, float]] = []
        q_list = query_vec.tolist()
        for chunk in self.chunks:
            if repository_id is not None and chunk.repository_id != repository_id:
                continue
            chunk_vec = self.embeddings.get(chunk.chunk_id)
            if not chunk_vec:
                continue
            sim = cosine_similarity(q_list, chunk_vec)
            if sim > 0.0:
                scored_fallback.append((chunk, sim))

        scored_fallback.sort(key=lambda x: x[1], reverse=True)
        return scored_fallback[:top_k]

    def retrieve_from_db(
        self,
        db: Session,
        query: str,
        top_k: int = 5,
        repository_id: Optional[int] = None,
    ) -> List[Tuple[CodeChunk, float]]:
        """
        Execute vector similarity search directly in PostgreSQL via pgvector (<=> cosine distance)
        when connected to PostgreSQL+pgvector, falling back to in-memory cosine similarity on SQLite.
        """
        dialect_name = getattr(getattr(db, "bind", None), "dialect", None)
        is_pg = getattr(dialect_name, "name", "") == "postgresql"
        if is_pg and HAS_PGVECTOR:
            from sqlalchemy import text
            query_vec = self.embedder.embed_text(query)
            vec_literal = "[" + ",".join(f"{float(x):.8f}" for x in query_vec) + "]"
            dist_expr = text("embedding <=> CAST(:qvec AS vector)")
            sim_expr = text("(1.0 - (embedding <=> CAST(:qvec AS vector))) AS sim")
            q = db.query(CodeChunkRecord, sim_expr)
            if repository_id is not None:
                q = q.filter(CodeChunkRecord.repository_id == repository_id)
            q = q.filter(CodeChunkRecord.embedding.isnot(None)).order_by(dist_expr).params(qvec=vec_literal).limit(top_k)
            results: List[Tuple[CodeChunk, float]] = []
            for r, sim in q.all():
                sim_f = float(sim or 0.0)
                if sim_f <= 0.0:
                    continue
                results.append((
                    CodeChunk(
                        chunk_id=r.chunk_id,
                        repository_id=r.repository_id,
                        file_path=r.file_path,
                        language=r.language,
                        symbol_name=r.symbol_name,
                        symbol_type=r.symbol_type,
                        start_line=r.start_line,
                        end_line=r.end_line,
                        content=r.content,
                        commit_sha=r.commit_sha,
                        associated_node_id=r.associated_node_id,
                        parent_file=r.parent_file,
                        imports=r.imports or [],
                        embedding_model=r.embedding_model,
                    ),
                    sim_f,
                ))
            return results
        return self.retrieve(query=query, top_k=top_k, repository_id=repository_id)

    @staticmethod
    def save_chunks_to_db(
        db: Session,
        repository_id: int,
        chunks: List[CodeChunk],
        embedder: Optional[BaseEmbedder] = None,
        dim: int = 384
    ) -> None:
        """Persist code chunks and their embeddings into the PostgreSQL database.

        For existing chunks (same chunk_id), ALL fields are updated — including content,
        line numbers, and commit_sha — so that changes from new commits are reflected
        immediately in the chatbot's retrieval results.
        """
        emb_engine = embedder or get_default_embedder()
        existing_records = {
            r.chunk_id: r
            for r in db.query(CodeChunkRecord).filter(CodeChunkRecord.repository_id == repository_id).all()
        }
        texts = [format_contextual_chunk_text(c) for c in chunks]
        if hasattr(emb_engine, "embed_texts"):
            embeddings = emb_engine.embed_texts(texts)
        else:
            embeddings = [emb_engine.embed_text(t) for t in texts]

        for c, emb in zip(chunks, embeddings):

            rec = existing_records.get(c.chunk_id)
            if not rec:
                rec = CodeChunkRecord(
                    chunk_id=c.chunk_id,
                    repository_id=repository_id,
                    file_path=c.file_path,
                    language=c.language,
                    symbol_name=c.symbol_name,
                    symbol_type=c.symbol_type,
                    start_line=c.start_line,
                    end_line=c.end_line,
                    content=c.content,
                    commit_sha=c.commit_sha,
                    associated_node_id=c.associated_node_id,
                    parent_file=c.parent_file,
                    imports=c.imports,
                    embedding_model=emb_engine.model_name,
                    embedding=emb
                )
                db.add(rec)
            else:
                # Update ALL fields so that changed files after a new commit are reflected
                rec.file_path = c.file_path
                rec.language = c.language
                rec.symbol_name = c.symbol_name
                rec.symbol_type = c.symbol_type
                rec.start_line = c.start_line
                rec.end_line = c.end_line
                rec.content = c.content
                rec.commit_sha = c.commit_sha
                rec.associated_node_id = c.associated_node_id
                rec.parent_file = c.parent_file
                rec.imports = c.imports
                rec.embedding_model = emb_engine.model_name
                rec.embedding = emb
        db.commit()

    @staticmethod
    def delete_chunks_for_files(db: Session, repository_id: int, file_paths: List[str]) -> int:
        """Delete all chunk records for a set of changed file paths in a repository.

        Called before re-indexing changed files so stale chunks (e.g. deleted symbols
        or relocated functions) are not left behind in the database.
        Returns the number of records deleted.
        """
        if not file_paths:
            return 0
        deleted = (
            db.query(CodeChunkRecord)
            .filter(
                CodeChunkRecord.repository_id == repository_id,
                CodeChunkRecord.file_path.in_(file_paths)
            )
            .delete(synchronize_session=False)
        )
        db.commit()
        return deleted

    @staticmethod
    def load_chunks_from_db(db: Session, repository_id: int) -> List[CodeChunk]:
        """Load repository code chunks from PostgreSQL database."""
        records = db.query(CodeChunkRecord).filter(CodeChunkRecord.repository_id == repository_id).all()
        chunks = []
        for r in records:
            stored_emb = None
            if r.embedding is not None:
                try:
                    stored_emb = [float(x) for x in r.embedding]
                except Exception:
                    stored_emb = None
            chunks.append(
                CodeChunk(
                    chunk_id=r.chunk_id,
                    repository_id=r.repository_id,
                    file_path=r.file_path,
                    language=r.language,
                    symbol_name=r.symbol_name,
                    symbol_type=r.symbol_type,
                    start_line=r.start_line,
                    end_line=r.end_line,
                    content=r.content,
                    commit_sha=r.commit_sha,
                    associated_node_id=r.associated_node_id,
                    parent_file=r.parent_file,
                    imports=r.imports or [],
                    embedding=stored_emb,
                    embedding_model=r.embedding_model,
                )
            )
        return chunks
