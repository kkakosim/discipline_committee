"""Glue: cache-aware paper retrieval and the scoring pipeline."""
from __future__ import annotations

import time
from collections import Counter

from . import db, embeddings, llm, openalex
from .config import settings

TOP_K_FOR_SCORE = 5   # mean of the k most similar papers gives the similarity score
TOP_K_FOR_JUDGE = 8   # papers shown to Claude per subarea


class NoWorksError(LookupError):
    pass


def load_author_works(author_id: str, force_refresh: bool = False) -> tuple[dict, list[dict], dict]:
    """Return (author profile, works, cache info), fetching from OpenAlex only when needed."""
    author, fetched_at = db.get_author(author_id)
    age_days = (time.time() - fetched_at) / 86400 if fetched_at else None
    stale = age_days is None or age_days > settings.cache_max_age_days
    if force_refresh or stale:
        try:
            author = openalex.get_author(author_id)
            # Merged OpenAlex IDs redirect to the surviving ID; store under the requested
            # ID so later lookups hit the cache.
            author = {**author, "canonical_id": author["id"], "id": author_id}
            db.save_author(author)
            db.replace_works(author_id, openalex.fetch_works(author["canonical_id"]))
            info = {"source": "openalex", "fetched_at": time.time()}
        except openalex.OpenAlexError:
            if fetched_at is None:
                raise
            info = {"source": "cache (refresh failed)", "fetched_at": fetched_at}
    else:
        info = {"source": "cache", "fetched_at": fetched_at}
    return author, db.get_works(author_id), info


def profile_summary(works: list[dict]) -> dict:
    years = [w["year"] for w in works if w.get("year")]
    topics = Counter(t for w in works for t in w.get("topics", [])[:1])
    cited = sorted(works, key=lambda w: w.get("cited_by_count") or 0, reverse=True)[:30]
    return {
        "papers": len(works),
        "papers_with_abstract": sum(1 for w in works if w.get("abstract")),
        "years": [min(years), max(years)] if years else None,
        "most_frequent_primary_topics": [f"{t} ({n})" for t, n in topics.most_common(15)],
        "most_cited_titles": [f"{w['title']} ({w.get('year')})" for w in cited],
    }


def assess(author_id: str, field_description: str, force_refresh: bool = False) -> dict:
    author, works, cache = load_author_works(author_id, force_refresh)
    if not works:
        raise NoWorksError("No papers found for this researcher in OpenAlex.")

    decomp = llm.decompose_field(field_description)
    # Make subarea names unique, since results are matched back by name.
    seen: set[str] = set()
    for s in decomp.subareas:
        base, n = s.name.strip(), 2
        while s.name.strip().lower() in seen:
            s.name, n = f"{base} ({n})", n + 1
        seen.add(s.name.strip().lower())
    queries = [f"{s.name}. {s.description} {' '.join(s.keywords)}" for s in decomp.subareas]
    sims, backend = embeddings.similarities(queries, works)

    per_subarea_works: dict[str, list[dict]] = {}
    sim_scores: dict[str, float] = {}
    for s, row in zip(decomp.subareas, sims):
        order = sorted(range(len(works)), key=lambda i: row[i], reverse=True)
        top = order[:TOP_K_FOR_SCORE]
        mean_top = sum(row[i] for i in top) / len(top)
        sim_scores[s.name] = embeddings.to_percent(mean_top, backend)
        per_subarea_works[s.name] = [works[i] for i in order[:TOP_K_FOR_JUDGE]]

    judgment = llm.judge_match(author, decomp, per_subarea_works, profile_summary(works))
    by_name = {j.name.strip().lower(): j for j in judgment.subareas}
    own_names = {s.name.strip().lower() for s in decomp.subareas}
    same_shape = len(judgment.subareas) == len(decomp.subareas)

    w_ai = settings.ai_weight
    rows, overall = [], 0.0
    works_by_id = {w["id"]: w for w in works}
    for i, s in enumerate(decomp.subareas):
        j = by_name.get(s.name.strip().lower())
        if j is None and same_shape and judgment.subareas[i].name.strip().lower() not in own_names:
            j = judgment.subareas[i]  # Claude reworded the name but kept the order
        ai = max(0, min(100, j.score)) if j else 0
        combined = round(w_ai * ai + (1 - w_ai) * sim_scores[s.name], 1)
        overall += s.weight * combined
        evidence = [works_by_id[e] for e in (j.evidence_work_ids if j else []) if e in works_by_id][:5]
        rows.append({
            "name": s.name,
            "description": s.description,
            "weight": s.weight,
            "ai_score": ai,
            "similarity_score": sim_scores[s.name],
            "combined_score": combined,
            "justification": j.justification if j else "No judgment returned for this subarea.",
            "evidence": [{"id": e["id"], "title": e["title"], "year": e.get("year"), "doi": e.get("doi")} for e in evidence],
        })

    result = {
        "author": author,
        "field_name": decomp.field_name,
        "field_description": field_description,
        "overall_percent": round(overall, 1),
        "overall_justification": judgment.overall_justification,
        "subareas": rows,
        "method": {
            "model": settings.claude_model,
            "similarity_backend": backend,
            "ai_weight": w_ai,
            "papers_considered": len(works),
        },
        "cache": cache,
    }
    result["assessment_id"] = db.save_assessment(author_id, field_description, result)
    return result
