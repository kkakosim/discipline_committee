"""Text similarity between subareas and papers.

Uses a sentence-transformers model when installed (requirements-embeddings.txt),
otherwise a built-in TF-IDF fallback so the app runs with no heavy dependencies.
Paper vectors from the neural model are cached in SQLite.
"""
from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from functools import lru_cache

from . import db
from .config import settings

TOKEN_RE = re.compile(r"[a-z][a-z0-9\-]{2,}")
STOP = set(
    "the and for with from that this these those are was were been being have has had not but can "
    "its into onto than then there their which while where when who whom what how our use used using "
    "based study studies paper results result show shows shown also between within over under such "
    "more most less least many much very each other both all any some may might will would could should "
    "new two three one via per however here we they them his her she him you your about among across".split()
)


def work_text(w: dict) -> str:
    parts = [w.get("title") or "", w.get("abstract") or "", " ".join(w.get("keywords") or []), " ".join(w.get("topics") or [])]
    return ". ".join(p for p in parts if p)


def _cos(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


@lru_cache(maxsize=1)
def _st_model():
    try:
        from sentence_transformers import SentenceTransformer
    except ImportError:
        return None
    return SentenceTransformer(settings.embedding_model)


def backend_name() -> str:
    return settings.embedding_model if _st_model() is not None else "tfidf"


# Map raw cosine to 0-100. These ranges are guesses tuned by eye and should be
# calibrated on real examples: (cosine that means "unrelated", cosine that means "same topic").
CALIBRATION = {"tfidf": (0.02, 0.30), "neural": (0.15, 0.65)}


def to_percent(cos: float, backend: str) -> float:
    lo, hi = CALIBRATION["tfidf" if backend == "tfidf" else "neural"]
    return round(100 * min(1.0, max(0.0, (cos - lo) / (hi - lo))), 1)


def _tokens(text: str) -> list[str]:
    return [t for t in TOKEN_RE.findall(text.lower()) if t not in STOP]


def _tfidf_similarities(queries: list[str], docs: list[str]) -> list[list[float]]:
    doc_toks = [Counter(_tokens(d)) for d in docs]
    q_toks = [Counter(_tokens(q)) for q in queries]
    n = len(docs) + len(queries)
    df: Counter = Counter()
    for c in doc_toks + q_toks:
        df.update(c.keys())
    idf = {t: math.log((1 + n) / (1 + f)) + 1 for t, f in df.items()}

    def vec(c: Counter) -> dict[str, float]:
        v = {t: (1 + math.log(k)) * idf[t] for t, k in c.items()}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
        return {t: x / norm for t, x in v.items()}

    dv = [vec(c) for c in doc_toks]
    out = []
    for q in q_toks:
        qv = vec(q)
        out.append([sum(w * d.get(t, 0.0) for t, w in qv.items()) for d in dv])
    return out


def similarities(queries: list[str], works: list[dict]) -> tuple[list[list[float]], str]:
    """Matrix [query][work] of cosine similarities, plus the backend used."""
    model = _st_model()
    if model is None or not works:
        return _tfidf_similarities(queries, [work_text(w) for w in works]), "tfidf"

    # Key by work id plus a hash of its text, so a refreshed abstract gets re-embedded.
    keys = [f'{w["id"]}:{hashlib.sha1(work_text(w).encode()).hexdigest()[:12]}' for w in works]
    cached = db.get_embeddings(keys, settings.embedding_model)
    missing = [(k, w) for k, w in zip(keys, works) if k not in cached]
    if missing:
        vecs = model.encode([work_text(w) for _, w in missing], batch_size=32, normalize_embeddings=True)
        new = {k: [float(x) for x in v] for (k, _), v in zip(missing, vecs)}
        db.save_embeddings(new, settings.embedding_model)
        cached.update(new)
    qv = model.encode(queries, normalize_embeddings=True)
    return [[_cos(list(q), cached[k]) for k in keys] for q in qv], settings.embedding_model
