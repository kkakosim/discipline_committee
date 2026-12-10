"""Screening a large pool before a ranking, so Claude scores only a shortlist.

Stage 0 (free, local): similarity of each researcher's cached papers to the discipline's subareas (the same
embedding measure the full scoring uses) and the formal-title (APELLA) match, which is cached per subject.
Stage 1 (Haiku, cheap): a relevance rating from a compact profile (topics, keywords, most cited titles,
APELLA subject), only for the researchers that passed stage 0.
Stage 2 (the user): the suggested researchers are pre-ticked; the user confirms the shortlist. Rankings of
the discipline (and re-scoring) then cover only the shortlist.
"""
from __future__ import annotations

import threading
import time
import traceback
from collections import Counter

from . import db, embeddings, llm, service
from .config import settings

_running: set[int] = set()
_lock = threading.Lock()


def profile(author: dict, works: list[dict], apella: str | None) -> dict:
    topics = Counter(t for w in works for t in (w.get("topics") or [])[:1])
    kws = Counter(k.lower() for w in works for k in (w.get("keywords") or [])[:5])
    cited = sorted(works, key=lambda w: w.get("cited_by_count") or 0, reverse=True)[:10]
    return {"id": author["id"], "apella_field": apella or None, "papers": len(works),
            "topics": [t for t, _ in topics.most_common(8)], "keywords": [k for k, _ in kws.most_common(15)],
            "most_cited_titles": [w["title"] for w in cited]}


def similarity_index(works: list[dict], decomp: llm.FieldDecomposition) -> float:
    """Weighted mean over subareas of the mean similarity of the 5 closest papers (0-100), as in the scoring."""
    if not works:
        return 0.0
    queries = [f"{s.name}. {s.description} {' '.join(s.keywords)}" for s in decomp.subareas]
    sims, backend = embeddings.similarities(queries, works)
    total = 0.0
    for s, row in zip(decomp.subareas, sims):
        top = sorted(row, reverse=True)[: service.TOP_K_FOR_SCORE]
        total += s.weight * embeddings.to_percent(sum(top) / len(top), backend)
    return round(total, 1)


def get(did: int) -> dict:
    """The latest screening, the confirmed shortlist and what a new screening would cost."""
    d = service.get_discipline(did)
    sc = db.get_screen(did) or {}
    pool = db.pool_ids()
    screened = {r["author_id"] for r in sc.get("rows", [])}
    fresh = sc.get("discipline_key") == d["key"]
    new = [a for a in pool if a not in screened] if sc else pool
    return {**sc, "running": did in _running, "current": fresh, "pool": len(pool), "not_screened": len(new),
            "shortlist": sc.get("shortlist"), "required_above": settings.screen_required_above,
            "estimate": estimate(d, sc if fresh else {}, pool)}


def estimate(d: dict, sc: dict, pool: list[str]) -> dict:
    """Stage 1 is the only Claude cost (plus formal-title matches for new APELLA subjects)."""
    known = {r["author_id"] for r in sc.get("rows", []) if r.get("ai") is not None}
    n_ai = sum(1 for a in pool if a not in known) if settings.screen_ai else 0
    # ~450 input tokens and ~30 output tokens per profile, in groups of 20 with a shared prompt.
    ai_usd = service._price("screen", n_ai * 450 + (n_ai // llm.SCREEN_GROUP + 1) * 600, n_ai * 30) if n_ai else 0
    subjects = {db.get_apella_field(a) for a in pool} - {None, ""}
    n_formal = sum(1 for s in subjects if service.formal_match(d, s, compute=False) is None)
    return {"profiles_for_ai": n_ai, "formal_matches_needed": n_formal,
            "claude_usd": round(ai_usd + n_formal * service._price("formal", 1200, 150), 3),
            "note": "At most this many profiles go to the cheap model; only researchers that pass the free stage are sent."}


def start(did: int) -> dict:
    d = service.get_discipline(did)
    with _lock:
        if did in _running:
            raise service.NotFound("A screening of this discipline is already running")
        _running.add(did)
    threading.Thread(target=_screen, args=(d,), daemon=True).start()
    return get(did)


def _screen(d: dict) -> None:
    did = d["id"]
    prev = db.get_screen(did) or {}
    try:
        decomp = service.ensure_decomposition(d)
        d = service.get_discipline(did)
        old = {r["author_id"]: r for r in prev.get("rows", [])} if prev.get("discipline_key") == d["key"] else {}
        experts = {e["author_id"] for e in db.list_experts(did)}
        rows, profiles = [], {}
        for aid in db.pool_ids():
            author, _ = db.get_author(aid)
            works = db.get_works(aid)
            apella = db.get_apella_field(aid)
            fm = service.formal_match_safe(d, apella)
            prev_result = db.find_result(d["key"], aid)
            row = {"author_id": aid, "name": (author or {}).get("name") or aid,
                   "institution": ((author or {}).get("institutions") or [""])[0], "papers": len(works),
                   "apella_field": apella, "formal": fm["score"] if fm else None,
                   "similarity": similarity_index(works, decomp), "expert": aid in experts,
                   "scored": bool(prev_result), "ai": None, "ai_reason": None}
            if aid in old and old[aid].get("ai") is not None:  # unchanged discipline: keep the earlier rating
                row["ai"], row["ai_reason"] = old[aid]["ai"], old[aid]["ai_reason"]
            rows.append(row)
            if author:
                profiles[aid] = profile({**author, "id": aid}, works, apella)
        # Stage 0
        for r in rows:
            r["stage0"] = (r["similarity"] >= settings.screen_min_similarity
                           or (r["formal"] or 0) >= settings.screen_min_formal or r["expert"])
        if sum(r["stage0"] for r in rows) < settings.screen_min_keep:
            for r in sorted(rows, key=lambda r: -r["similarity"])[: settings.screen_min_keep]:
                r["stage0"] = True
        # Stage 1
        error = None
        if settings.screen_ai:
            todo = [profiles[r["author_id"]] for r in rows if r["stage0"] and r["ai"] is None and r["author_id"] in profiles]
            if todo:
                try:
                    verdicts = llm.screen_profiles(f"{d['title']}\n\n{d['description']}", [s.name for s in decomp.subareas], todo)
                    for r in rows:
                        v = verdicts.get(r["author_id"])
                        if v:
                            r["ai"], r["ai_reason"] = v.relevance, v.reason
                except llm.LLMError as e:
                    error = f"Cheap-model check failed ({e}); suggestions use the free stage only."
        for r in rows:
            ai_ok = r["ai"] >= settings.screen_ai_min if r["ai"] is not None else (not settings.screen_ai or bool(error))
            r["suggested"] = r["expert"] or (r["stage0"] and (ai_ok or (r["formal"] or 0) >= settings.screen_min_formal))
        rows.sort(key=lambda r: (not r["suggested"], -(r["ai"] if r["ai"] is not None else -1), -r["similarity"]))
        counts = {"pool": len(rows), "stage0": sum(r["stage0"] for r in rows),
                  "ai_rated": sum(r["ai"] is not None for r in rows), "suggested": sum(r["suggested"] for r in rows)}
        db.save_screen(did, {"discipline_key": d["key"], "screened_at": time.time(), "rows": rows, "counts": counts,
                             "error": error, "shortlist": prev.get("shortlist"),
                             "settings": {"min_similarity": settings.screen_min_similarity,
                                          "min_formal": settings.screen_min_formal, "ai": settings.screen_ai,
                                          "ai_min": settings.screen_ai_min, "ai_model": settings.model_for("screen")}})
    except Exception as e:
        traceback.print_exc()
        db.save_screen(did, {**prev, "error": f"Screening failed: {e}"})
    finally:
        with _lock:
            _running.discard(did)


def set_shortlist(did: int, author_ids: list[str] | None) -> dict:
    """Confirm the shortlist (None clears it: rankings then cover the whole pool again, if it is small enough)."""
    service.get_discipline(did)
    sc = db.get_screen(did) or {}
    pool = set(db.pool_ids())
    sc["shortlist"] = {"author_ids": [a for a in dict.fromkeys(author_ids) if a in pool], "confirmed_at": time.time()} \
        if author_ids is not None else None
    db.save_screen(did, sc)
    return get(did)




def change_shortlist(did: int, add: list[str] = (), remove: list[str] = ()) -> dict:
    """Add researchers from the pool to the shortlist (creating it if needed) or take them off it."""
    service.get_discipline(did)
    sc = db.get_screen(did) or {}
    pool = set(db.pool_ids())
    cur = list((sc.get("shortlist") or {}).get("author_ids") or [])
    cur += [a for a in add if a in pool and a not in cur]
    cur = [a for a in cur if a not in set(remove)]
    sc["shortlist"] = {"author_ids": cur, "confirmed_at": time.time()}
    db.save_screen(did, sc)
    return get(did)
