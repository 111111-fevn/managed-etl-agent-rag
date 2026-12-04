"""Hybrid retrieval (BM25 + vector + exact domain terms + RRF + MMR / optional HTTP Rerank)."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import logging
import math
import re
from threading import Lock
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit

import httpx

from ..config import Settings

logger = logging.getLogger(__name__)

_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{1,63}|\d+(?:\.\d+)?")
_CJK_SEQ_RE = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_HASH_DIM = 256
_MAX_EMBED_BATCH_ITEMS = 8
_MAX_EMBED_BATCH_CHARS = 1600

_RERANK_POOL_LOCK = Lock()
_RERANK_POOLS: dict[float, httpx.Client] = {}


def build_embedding_query_text(
    query: str,
    exact_terms: Sequence[str] = (),
    error_codes: Sequence[str] = (),
    *,
    max_chars: int = _MAX_EMBED_BATCH_CHARS,
) -> str:
    """Build a bounded query string for embedding endpoints so TEI max-batch-tokens is never exceeded."""
    parts: list[str] = []
    if error_codes:
        parts.append(" ".join(e.strip() for e in error_codes if e and e.strip()))
    if query and query.strip():
        parts.append(query.strip())
    if exact_terms:
        parts.append(" ".join(t.strip() for t in exact_terms[:16] if t and t.strip()))
    combined = " ".join(p for p in parts if p).strip()
    if len(combined) <= max_chars:
        return combined
    return combined[:max_chars].rstrip()


def _get_rerank_client(timeout: float) -> httpx.Client:
    with _RERANK_POOL_LOCK:
        client = _RERANK_POOLS.get(timeout)
        if client is None:
            client = httpx.Client(timeout=timeout, follow_redirects=False, trust_env=False)
            _RERANK_POOLS[timeout] = client
        return client


def close_rerank_clients() -> None:
    with _RERANK_POOL_LOCK:
        for client in list(_RERANK_POOLS.values()):
            try:
                client.close()
            except Exception:
                pass
        _RERANK_POOLS.clear()


@dataclass(frozen=True)
class RankInput:
    """Strongly typed input bundle for hybrid_rank_chunks."""

    query: str
    chunks: Sequence["StoredChunk"]
    top_k: int
    exact_terms: Sequence[str] = ()
    error_codes: Sequence[str] = ()
    source_kind_boosts: Mapping[str, float] | None = None
    use_mmr: bool = True
    mmr_lambda: float = 0.75
    pg_bm25_scores: Mapping[str, float] | None = None
    pg_vector_scores: Mapping[str, float] | None = None
    query_vector: Sequence[float] | None = None
    embedding_mode: str = "lexical_hash_fallback"
    query_text: str | None = None


@dataclass(frozen=True)
class StoredChunk:
    id: str
    scope: str
    tenant_id: str | None
    project_id: str | None
    source_kind: str
    ref_id: str
    parent_ref_id: str | None
    title: str
    content: str
    content_sha256: str
    metadata: dict[str, Any]
    embedding: tuple[float, ...] | None = None
    embedding_model: str | None = None
    updated_at: str | None = None


@dataclass(frozen=True)
class ScoredHit:
    chunk: StoredChunk
    score: float
    bm25_score: float
    vector_score: float
    exact_score: float
    rerank_score: float | None
    matched_terms: tuple[str, ...]
    routes: tuple[str, ...]


def tokenize_domain_text(text: str) -> list[str]:
    """Tokenize mixed Chinese prose and English/SQL/error-code identifiers."""
    tokens: list[str] = []
    lowered = text.lower()
    for match in _IDENT_RE.finditer(lowered):
        raw = match.group(0)
        tokens.append(raw)
        if "_" in raw or "." in raw or "-" in raw:
            parts = [part for part in re.split(r"[_.-]+", raw) if len(part) >= 2]
            tokens.extend(parts)
    for match in _CJK_SEQ_RE.finditer(text):
        seq = match.group(0)
        if len(seq) == 1:
            tokens.append(seq)
        else:
            for idx in range(len(seq) - 1):
                tokens.append(seq[idx : idx + 2])
            if len(seq) <= 6:
                tokens.append(seq)
    return tokens


def lexical_hash_vector(text: str, dim: int = _HASH_DIM) -> list[float]:
    """Deterministic unit-normalized hashed feature vector for offline lexical_hybrid mode."""
    vec = [0.0] * dim
    tokens = tokenize_domain_text(text)
    if not tokens:
        return vec
    for tok in tokens:
        digest = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()
        bucket = int.from_bytes(digest[:4], "big") % dim
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[bucket] += sign
    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 0.0:
        vec = [v / norm for v in vec]
    return vec


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return max(-1.0, min(1.0, dot / (na * nb)))


def _allowed_endpoints(settings: Settings) -> set[str]:
    return {entry.strip().rstrip("/") for entry in settings.model_endpoint_allowlist.split(",") if entry.strip()}


def _is_endpoint_allowed(url: str, settings: Settings) -> bool:
    allowlist = _allowed_endpoints(settings)
    if not allowlist:
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        return False
    normalized = url.strip().rstrip("/")
    return normalized in allowlist


class EmbeddingClient:
    """OpenAI-compatible embedding client with connection pooling and explicit offline fallback reporting."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._client_lock = Lock()
        self._http_client: httpx.Client | None = None

    def _get_http_client(self, timeout: float) -> httpx.Client:
        with self._client_lock:
            if self._http_client is None:
                self._http_client = httpx.Client(timeout=timeout, follow_redirects=False, trust_env=False)
            return self._http_client

    def close(self) -> None:
        with self._client_lock:
            if self._http_client is not None:
                try:
                    self._http_client.close()
                except Exception:
                    pass
                self._http_client = None

    @property
    def configured(self) -> bool:
        return bool(self.settings.embedding_base_url and self.settings.embedding_model)

    @property
    def model_name(self) -> str:
        return self.settings.embedding_model or "lexical_hash_v1"

    def _chunk_batches(self, texts: list[str]) -> list[list[str]]:
        batches: list[list[str]] = []
        current: list[str] = []
        current_chars = 0
        for text in texts:
            tlen = len(text)
            if current and (
                len(current) >= _MAX_EMBED_BATCH_ITEMS or current_chars + tlen > _MAX_EMBED_BATCH_CHARS
            ):
                batches.append(current)
                current = []
                current_chars = 0
            current.append(text)
            current_chars += tlen
        if current:
            batches.append(current)
        return batches

    def embed(self, texts: list[str]) -> tuple[list[list[float]], str]:
        if not texts:
            return [], "none"
        if not self.configured:
            return [lexical_hash_vector(t) for t in texts], "lexical_hash_fallback"

        endpoint = self.settings.embedding_base_url.rstrip("/") + "/embeddings"
        if not _is_endpoint_allowed(endpoint, self.settings):
            return [lexical_hash_vector(t) for t in texts], "lexical_hash_fallback_allowlist_blocked"

        headers = {"Content-Type": "application/json"}
        if self.settings.embedding_api_key is not None:
            api_key = self.settings.embedding_api_key.get_secret_value().strip()
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
        timeout = self.settings.embedding_timeout or self.settings.model_request_timeout
        expected_dim = self.settings.embedding_dimension
        all_vectors: list[list[float]] = []
        try:
            client = self._get_http_client(timeout)
            for batch in self._chunk_batches(texts):
                response = client.post(
                    endpoint,
                    headers=headers,
                    json={"model": self.settings.embedding_model, "input": batch},
                    timeout=timeout,
                )
                response.raise_for_status()
                payload = response.json()
                rows = sorted(payload["data"], key=lambda item: item["index"])
                batch_vectors = [list(map(float, row["embedding"])) for row in rows]
                if len(batch_vectors) != len(batch):
                    raise ValueError("embedding count mismatch")
                for vec in batch_vectors:
                    if not vec or not all(math.isfinite(v) for v in vec):
                        raise ValueError("embedding contains empty or non-finite values")
                    if expected_dim is not None and len(vec) != expected_dim:
                        raise ValueError(f"embedding dimension mismatch: got {len(vec)}, expected {expected_dim}")
                    if all_vectors and len(vec) != len(all_vectors[0]):
                        raise ValueError("inconsistent embedding dimensions across batch")
                all_vectors.extend(batch_vectors)
            return all_vectors, "openai_compatible"
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            logger.warning("Embedding HTTP error status=%s endpoint=%s; falling back to lexical hash", status, endpoint)
            tag = "lexical_hash_fallback_http_4xx" if 400 <= status < 500 else "lexical_hash_fallback_http_5xx"
            return [lexical_hash_vector(t) for t in texts], tag
        except Exception as exc:
            logger.warning("Embedding endpoint unavailable (%s); falling back to lexical hash", exc.__class__.__name__)
            return [lexical_hash_vector(t) for t in texts], "lexical_hash_fallback_unreachable"


def _external_rerank(
    settings: Settings,
    query: str,
    documents: list[str],
    top_n: int,
) -> tuple[dict[int, float] | None, str]:
    if not settings.rerank_base_url:
        return None, "rrf_mmr"
    endpoint = settings.rerank_base_url.rstrip("/")
    if not endpoint.endswith("/rerank"):
        endpoint = endpoint + "/rerank"
    if not _is_endpoint_allowed(endpoint, settings):
        return None, "rrf_mmr_allowlist_blocked"
    headers = {"Content-Type": "application/json"}
    if settings.rerank_api_key is not None:
        rerank_key = settings.rerank_api_key.get_secret_value().strip()
        if rerank_key:
            headers["Authorization"] = f"Bearer {rerank_key}"
    body: dict[str, Any] = {"query": query, "documents": documents, "top_n": min(top_n, len(documents))}
    if settings.rerank_model:
        body["model"] = settings.rerank_model
    try:
        client = _get_rerank_client(settings.rerank_timeout)
        response = client.post(endpoint, headers=headers, json=body, timeout=settings.rerank_timeout)
        response.raise_for_status()
        data = response.json()
        results = data.get("results") or data.get("data") or []
        scores: dict[int, float] = {}
        for item in results:
            idx = int(item["index"])
            score = float(item.get("relevance_score", item.get("score", 0.0)))
            scores[idx] = score
        if scores:
            return scores, "external_http"
    except Exception:
        return None, "rrf_mmr_fallback"
    return None, "rrf_mmr_fallback"


def _bm25_scores(query_tokens: list[str], chunks: Sequence[StoredChunk]) -> dict[str, float]:
    """In-scope Okapi BM25 over hard-filtered tenant/project/global chunks."""
    if not query_tokens or not chunks:
        return {}
    k1 = 1.5
    b = 0.75
    doc_tokens: dict[str, list[str]] = {}
    doc_freq: dict[str, int] = {}
    total_len = 0
    for chunk in chunks:
        toks = tokenize_domain_text(f"{chunk.title}\n{chunk.ref_id}\n{chunk.content}")
        doc_tokens[chunk.id] = toks
        total_len += len(toks)
        for unique_tok in set(toks):
            doc_freq[unique_tok] = doc_freq.get(unique_tok, 0) + 1
    n_docs = len(chunks)
    avgdl = max(total_len / n_docs, 1.0)
    unique_query = list(dict.fromkeys(query_tokens))
    scores: dict[str, float] = {}
    for chunk in chunks:
        toks = doc_tokens[chunk.id]
        dl = len(toks)
        tf_map: dict[str, int] = {}
        for tok in toks:
            tf_map[tok] = tf_map.get(tok, 0) + 1
        score = 0.0
        for q in unique_query:
            tf = tf_map.get(q, 0)
            if tf <= 0:
                continue
            df = doc_freq.get(q, 0)
            idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
            denom = tf + k1 * (1.0 - b + b * dl / avgdl)
            score += idf * (tf * (k1 + 1.0)) / denom
        if score > 0.0:
            scores[chunk.id] = score
    return scores


def _compile_term_matcher(term: str) -> re.Pattern[str] | None:
    low = term.lower()
    if _ASCII_TOKEN_RE.match(low):
        return re.compile(rf"(?<![a-z0-9_]){re.escape(low)}(?![a-z0-9_])")
    return None


def _term_matches(term_low: str, pattern: re.Pattern[str] | None, text_low: str) -> bool:
    if pattern is not None:
        return pattern.search(text_low) is not None
    return term_low in text_low


def _exact_term_scores(
    exact_terms: Sequence[str],
    error_codes: Sequence[str],
    chunks: Sequence[StoredChunk],
) -> tuple[dict[str, float], dict[str, tuple[str, ...]]]:
    cleaned_terms = [(t.strip(), t.strip().lower(), _compile_term_matcher(t.strip())) for t in exact_terms if t and t.strip()]
    cleaned_errors = [(e.strip(), e.strip().lower(), _compile_term_matcher(e.strip())) for e in error_codes if e and e.strip()]
    scores: dict[str, float] = {}
    matched_map: dict[str, tuple[str, ...]] = {}
    for chunk in chunks:
        ref_low = chunk.ref_id.lower()
        title_low = chunk.title.lower()
        haystack = f"{ref_low}\n{title_low}\n{chunk.content.lower()}"
        hits: list[str] = []
        total = 0.0
        for code, low, pat in cleaned_errors:
            if _term_matches(low, pat, haystack):
                hits.append(code)
                # Strong precision boost when error_playbook or ref_id matches the exact gate error code.
                bonus = 3.0 if (chunk.source_kind == "error_playbook" or _term_matches(low, pat, ref_low)) else 1.5
                total += bonus
        for term, low, pat in cleaned_terms:
            if _term_matches(low, pat, haystack):
                if term not in hits:
                    hits.append(term)
                bonus = 1.6 if (_term_matches(low, pat, title_low) or _term_matches(low, pat, ref_low)) else 1.0
                total += bonus
        if total > 0.0:
            scores[chunk.id] = total
            matched_map[chunk.id] = tuple(hits)
    return scores, matched_map


def _sigmoid(val: float) -> float:
    clamped = max(-30.0, min(30.0, val))
    return 1.0 / (1.0 + math.exp(-clamped))


def _normalize_scores(values: Sequence[float], *, use_sigmoid_on_tie: bool = False) -> list[float]:
    if not values:
        return []
    lo = min(values)
    hi = max(values)
    span = hi - lo
    if span > 1e-9:
        return [(v - lo) / span for v in values]
    if use_sigmoid_on_tie:
        return [_sigmoid(v) for v in values]
    return [1.0 for _ in values]


def hybrid_rank_chunks(
    settings: Settings,
    rank_input: RankInput,
) -> tuple[list[ScoredHit], dict[str, Any]]:
    """Run RRF hybrid fusion + domain exact-term boost + normalized Rerank + MMR."""
    query = rank_input.query
    chunks = rank_input.chunks
    top_k = rank_input.top_k
    exact_terms = rank_input.exact_terms
    error_codes = rank_input.error_codes
    source_kind_boosts = rank_input.source_kind_boosts
    use_mmr = rank_input.use_mmr
    mmr_lambda = rank_input.mmr_lambda
    pg_bm25_scores = rank_input.pg_bm25_scores
    pg_vector_scores = rank_input.pg_vector_scores
    query_vector = rank_input.query_vector
    embedding_mode = rank_input.embedding_mode

    if not chunks:
        return [], {
            "retrieval_mode": "hybrid_pg" if embedding_mode == "openai_compatible" else "lexical_hybrid",
            "embedding_mode": embedding_mode,
            "rerank_mode": "rrf_mmr",
            "active_routes": [],
        }

    query_text = (
        rank_input.query_text
        if rank_input.query_text is not None
        else " ".join([query, *exact_terms, *error_codes]).strip()
    )
    query_tokens = tokenize_domain_text(query_text)

    active_routes: list[str] = []
    used_pg_bm25 = bool(pg_bm25_scores)
    if used_pg_bm25:
        bm25_map = dict(pg_bm25_scores)  # type: ignore[arg-type]
        active_routes.append("pg_search_bm25")
    else:
        bm25_map = _bm25_scores(query_tokens, chunks)
        active_routes.append("okapi_bm25")

    vector_map: dict[str, float] = {}
    if pg_vector_scores:
        vector_map = dict(pg_vector_scores)
        active_routes.append("pgvector_cosine")
    else:
        used_real_vec = embedding_mode == "openai_compatible" and query_vector is not None
        qvec = list(query_vector) if used_real_vec else lexical_hash_vector(query_text)
        hash_qvec: list[float] | None = None
        any_real_match = False
        for chunk in chunks:
            if used_real_vec and chunk.embedding and len(chunk.embedding) == len(qvec):
                sim = cosine_similarity(qvec, chunk.embedding)
                any_real_match = True
            else:
                if hash_qvec is None:
                    hash_qvec = lexical_hash_vector(query_text) if used_real_vec else qvec
                sim = cosine_similarity(hash_qvec, lexical_hash_vector(f"{chunk.title}\n{chunk.content}"))
            if sim > 0.0:
                vector_map[chunk.id] = sim
        active_routes.append("vector_cosine" if any_real_match else "lexical_hash_vector")

    exact_map, matched_map = _exact_term_scores(exact_terms, error_codes, chunks)
    if exact_terms or error_codes:
        active_routes.append("exact_domain_terms")

    # Reciprocal Rank Fusion (RRF, k=60) mirroring app.modules.4_retrievalAndFusion.fusion
    rrf_k = 60.0
    bm25_ranked = [cid for cid, _ in sorted(bm25_map.items(), key=lambda kv: (-kv[1], kv[0]))]
    vec_ranked = [cid for cid, _ in sorted(vector_map.items(), key=lambda kv: (-kv[1], kv[0]))]
    exact_ranked = [cid for cid, _ in sorted(exact_map.items(), key=lambda kv: (-kv[1], kv[0]))]

    bm25_pos = {cid: idx + 1 for idx, cid in enumerate(bm25_ranked)}
    vec_pos = {cid: idx + 1 for idx, cid in enumerate(vec_ranked)}
    exact_pos = {cid: idx + 1 for idx, cid in enumerate(exact_ranked)}

    boosts = dict(source_kind_boosts or {})
    if error_codes and "error_playbook" not in boosts:
        boosts["error_playbook"] = 1.35
    if error_codes and "engine_rule" not in boosts:
        boosts["engine_rule"] = 1.15

    pool: list[ScoredHit] = []
    for chunk in chunks:
        routes: list[str] = []
        fused = 0.0
        if chunk.id in bm25_pos:
            fused += 1.0 / (rrf_k + bm25_pos[chunk.id])
            routes.append("bm25")
        if chunk.id in vec_pos:
            fused += 1.0 / (rrf_k + vec_pos[chunk.id])
            routes.append("vector")
        if chunk.id in exact_pos:
            fused += 1.4 / (rrf_k + exact_pos[chunk.id])
            routes.append("exact_terms")
        if fused <= 0.0:
            continue
        multiplier = float(boosts.get(chunk.source_kind, 1.0))
        if multiplier <= 0.0:
            multiplier = 1.0
        pool.append(
            ScoredHit(
                chunk=chunk,
                score=fused * multiplier,
                bm25_score=bm25_map.get(chunk.id, 0.0),
                vector_score=vector_map.get(chunk.id, 0.0),
                exact_score=exact_map.get(chunk.id, 0.0),
                rerank_score=None,
                matched_terms=matched_map.get(chunk.id, ()),
                routes=tuple(routes),
            )
        )

    pool.sort(key=lambda h: (-h.score, h.chunk.ref_id))
    candidates = pool[: max(top_k * 3, 24)]

    # Optional external HTTP Rerank hook
    rerank_scores, rerank_mode = _external_rerank(
        settings,
        query_text,
        [f"{h.chunk.title}\n{h.chunk.content}" for h in candidates],
        top_n=max(top_k * 2, top_k),
    )
    if rerank_scores is not None:
        norm_rrf = _normalize_scores([h.score for h in candidates])
        present_indices = [idx for idx in range(len(candidates)) if idx in rerank_scores]
        present_raw = [rerank_scores[idx] for idx in present_indices]
        present_norm = _normalize_scores(present_raw, use_sigmoid_on_tie=True)
        norm_rerank_map = dict(zip(present_indices, present_norm))

        reranked: list[ScoredHit] = []
        for idx, hit in enumerate(candidates):
            rscore = rerank_scores.get(idx)
            if rscore is not None:
                combined = 0.7 * norm_rerank_map[idx] + 0.3 * norm_rrf[idx]
            else:
                combined = 0.3 * norm_rrf[idx]
            reranked.append(
                ScoredHit(
                    chunk=hit.chunk,
                    score=combined,
                    bm25_score=hit.bm25_score,
                    vector_score=hit.vector_score,
                    exact_score=hit.exact_score,
                    rerank_score=rscore,
                    matched_terms=hit.matched_terms,
                    routes=(*hit.routes, "rerank") if rscore is not None else hit.routes,
                )
            )
        reranked.sort(key=lambda h: (-h.score, h.chunk.ref_id))
        candidates = reranked

    if not use_mmr or len(candidates) <= 1:
        selected = candidates[:top_k]
    else:
        selected = _mmr_select(candidates, top_k=top_k, lam=mmr_lambda)

    retrieval_mode = (
        "hybrid_pgvector_bm25"
        if (embedding_mode == "openai_compatible" and used_pg_bm25)
        else "hybrid_vector_bm25"
        if embedding_mode == "openai_compatible"
        else "lexical_hybrid"
    )
    return selected, {
        "retrieval_mode": retrieval_mode,
        "embedding_mode": embedding_mode,
        "rerank_mode": rerank_mode,
        "active_routes": active_routes,
    }


def _mmr_select(candidates: Sequence[ScoredHit], *, top_k: int, lam: float) -> list[ScoredHit]:
    """Maximal Marginal Relevance diversity selection with non-negative relevance and mixed-dim safety."""
    if not candidates:
        return []
    raw_scores = [c.score for c in candidates]
    min_score = min(raw_scores)
    max_score = max(raw_scores)
    span = max_score - min_score

    emb_vectors: dict[str, Sequence[float] | None] = {c.chunk.id: c.chunk.embedding for c in candidates}
    lexical_cache: dict[str, list[float]] = {}

    def _lex_vec(chunk: StoredChunk) -> list[float]:
        vec = lexical_cache.get(chunk.id)
        if vec is None:
            vec = lexical_hash_vector(f"{chunk.title}\n{chunk.content}")
            lexical_cache[chunk.id] = vec
        return vec

    def _pair_sim(a: StoredChunk, b: StoredChunk) -> float:
        va = emb_vectors.get(a.id)
        vb = emb_vectors.get(b.id)
        if va and vb and len(va) == len(vb):
            return cosine_similarity(va, vb)
        return cosine_similarity(_lex_vec(a), _lex_vec(b))

    remaining = list(candidates)
    selected: list[ScoredHit] = [remaining.pop(0)]
    while remaining and len(selected) < top_k:
        best_idx = 0
        best_val = -1e9
        for idx, cand in enumerate(remaining):
            rel = ((cand.score - min_score) / span) if span > 1e-9 else 1.0
            max_sim = max(_pair_sim(cand.chunk, s.chunk) for s in selected)
            mmr_val = lam * rel - (1.0 - lam) * max_sim
            if mmr_val > best_val:
                best_val = mmr_val
                best_idx = idx
        selected.append(remaining.pop(best_idx))
    return selected
