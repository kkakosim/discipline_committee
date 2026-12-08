"""Business logic: researcher pool, discipline subareas, scoring and ranking runs."""
from __future__ import annotations

import datetime as dt
import hashlib
import threading
import time
import traceback
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from . import db, embeddings, llm, openalex
from .config import settings

TOP_K_FOR_SCORE = 5   # mean of the k most similar papers gives the similarity score
TOP_K_FOR_JUDGE = 8   # papers shown to Claude per subarea
PARALLEL_ASSESSMENTS = 3


class NotFound(LookupError):
    pass


# ---------- researchers ----------

def load_author_works(author_id: str, force_refresh: bool = False) -> tuple[dict, list[dict], dict]:
    """Return (profile, works, cache info), fetching from OpenAlex only when stale or forced."""
    author, fetched_at = db.get_author(author_id)
    age_days = (time.time() - fetched_at) / 86400 if fetched_at else None
    if force_refresh or age_days is None or age_days > settings.cache_max_age_days:
        try:
            fresh = openalex.get_author(author_id)
            # Merged OpenAlex IDs redirect to the surviving ID; keep the requested ID as our key.
            author = {**fresh, "canonical_id": fresh["id"], "id": author_id}
            db.save_author(author)
            db.replace_works(author_id, openalex.fetch_works(author["canonical_id"]))
            _, fetched_at = db.get_author(author_id)
            info = {"source": "openalex", "fetched_at": fetched_at}
        except openalex.OpenAlexError:
            if fetched_at is None:
                raise
            info = {"source": "cache (refresh failed)", "fetched_at": fetched_at}
    else:
        info = {"source": "cache", "fetched_at": fetched_at}
    return author, db.get_works(author_id), info


def add_to_pool(author_id: str) -> dict:
    author, works, _ = load_author_works(author_id)
    db.save_author(author, add_to_pool=True)
    return {**author, "cached_papers": len(works)}


# ---------- disciplines ----------

def discipline_key(d: dict) -> str:
    # Results are reused only while the text, model and score blend are unchanged.
    raw = f"{d['title']}\n{d['description']}\n{settings.claude_model}\n{settings.ai_weight}"
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def ensure_decomposition(d: dict) -> llm.FieldDecomposition:
    """Subareas for the discipline's current text; re-generated only after an edit."""
    key = discipline_key(d)
    if d.get("decomposition") and d.get("decomposition_key") == key:
        return llm.FieldDecomposition.model_validate(d["decomposition"])
    decomp = llm.decompose_field(f"{d['title']}\n\n{d['description']}")
    seen: set[str] = set()
    for s in decomp.subareas:  # names must be unique: results are matched back by name
        base, n = s.name.strip(), 2
        while s.name.strip().lower() in seen:
            s.name, n = f"{base} ({n})", n + 1
        seen.add(s.name.strip().lower())
    db.save_decomposition(d["id"], key, decomp.model_dump())
    return decomp


def get_discipline(did: int) -> dict:
    d = db.get_discipline(did)
    if d is None:
        raise NotFound("Discipline not found")
    d["key"] = discipline_key(d)
    d["decomposition_current"] = d.get("decomposition_key") == d["key"]
    return d


def discover(did: int, since_years: int = 10, limit: int = 25) -> list[dict]:
    d = get_discipline(did)
    decomp = ensure_decomposition(d)
    queries = [(s.name, s.weight) for s in decomp.subareas]
    since = dt.date.today().year - since_years
    pool = set(db.pool_ids())
    return [{**a, "in_pool": a["id"] in pool} for a in openalex.discover_authors(queries, since, limit)]


# ---------- scoring ----------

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


def score_author(author: dict, works: list[dict], decomp: llm.FieldDecomposition) -> dict:
    if not works:
        raise NotFound("No papers found for this researcher in OpenAlex.")
    queries = [f"{s.name}. {s.description} {' '.join(s.keywords)}" for s in decomp.subareas]
    sims, backend = embeddings.similarities(queries, works)

    per_subarea_works: dict[str, list[dict]] = {}
    sim_scores: dict[str, float] = {}
    for s, row in zip(decomp.subareas, sims):
        order = sorted(range(len(works)), key=lambda i: row[i], reverse=True)
        top = order[:TOP_K_FOR_SCORE]
        sim_scores[s.name] = embeddings.to_percent(sum(row[i] for i in top) / len(top), backend)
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
            "name": s.name, "weight": s.weight, "ai_score": ai,
            "similarity_score": sim_scores[s.name], "combined_score": combined,
            "justification": j.justification if j else "No judgment returned for this subarea.",
            "evidence": [{"id": e["id"], "title": e["title"], "year": e.get("year"), "doi": e.get("doi")} for e in evidence],
        })
    return {
        "author": author,
        "overall_percent": round(overall, 1),
        "overall_justification": judgment.overall_justification,
        "subareas": rows,
        "method": {"model": settings.claude_model, "similarity_backend": backend,
                   "ai_weight": w_ai, "papers_considered": len(works)},
    }


def assess_one(d: dict, decomp: llm.FieldDecomposition, author_id: str, force_refresh: bool) -> tuple[dict, bool]:
    """Score one researcher, reusing an earlier result for the same discipline text and papers."""
    author, works, cache = load_author_works(author_id, force_refresh)
    if not force_refresh:
        prev = db.find_result(d["key"], author_id, not_before=cache["fetched_at"] or 0)
        if prev:
            return prev, True
    result = score_author(author, works, decomp)
    result["cache"] = cache
    return result, False


# ---------- ranking runs ----------

_executor = ThreadPoolExecutor(max_workers=PARALLEL_ASSESSMENTS)


def start_run(did: int, author_ids: list[str] | None, force_refresh: bool = False) -> int:
    d = get_discipline(did)
    ids = author_ids if author_ids else db.pool_ids()
    if not ids:
        raise NotFound("No researchers to rank: add some to the pool first.")
    run_id = db.create_run(did, ids)
    threading.Thread(target=_run, args=(run_id, d, ids, force_refresh), daemon=True).start()
    return run_id


def _run(run_id: int, d: dict, ids: list[str], force_refresh: bool) -> None:
    try:
        db.update_run(run_id, status="analyzing discipline")
        decomp = ensure_decomposition(d)
        db.update_run(run_id, status="running", discipline_key=d["key"])

        def one(aid: str) -> None:
            try:
                result, _ = assess_one(d, decomp, aid, force_refresh)
                db.save_result(run_id, d["id"], d["key"], aid, result, None)
            except (openalex.OpenAlexError, llm.LLMError, NotFound) as e:
                db.save_result(run_id, d["id"], d["key"], aid, None, str(e))
            except Exception as e:  # keep the run going; record the failure
                traceback.print_exc()
                db.save_result(run_id, d["id"], d["key"], aid, None, f"Unexpected error: {e}")

        list(_executor.map(one, ids))
        db.update_run(run_id, status="done", finished_at=time.time())
    except Exception as e:
        db.update_run(run_id, status="failed", error=str(e), finished_at=time.time())


def run_report(run_id: int) -> dict:
    run = db.get_run(run_id)
    if run is None:
        raise NotFound("Run not found")
    names = {}
    for aid in run["author_ids"]:
        a, _ = db.get_author(aid)
        names[aid] = (a or {}).get("name") or aid
    done = {r["author_id"] for r in run["results"]}
    ranking = sorted(run["results"], key=lambda r: (r["overall_percent"] is None, -(r["overall_percent"] or 0)))
    for r in ranking:
        r["name"] = names.get(r["author_id"], r["author_id"])
    pending = [{"author_id": a, "name": names[a]} for a in run["author_ids"] if a not in done]
    return {**{k: run[k] for k in ("id", "discipline_id", "status", "error", "created_at", "finished_at")},
            "total": len(run["author_ids"]), "done": len(done), "ranking": ranking, "pending": pending}


def mark_interrupted_runs() -> None:
    """Runs live in this process; any left unfinished by a restart are marked as such."""
    with db.connect() as c:
        c.execute("UPDATE runs SET status = 'interrupted' WHERE status NOT IN ('done', 'failed', 'interrupted')")
