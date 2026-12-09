"""Business logic: researcher pool, discipline subareas, scoring and ranking runs."""
from __future__ import annotations

import datetime as dt
import hashlib
import re
import threading
import time
import traceback
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from . import legal, db, embeddings, llm, openalex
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
    raw = (f"{d['title']}\n{d['description']}\n{settings.model_for('judge')}\n{settings.ai_weight}\n"
           f"{hashlib.sha1(settings.elector_rules().encode()).hexdigest()}\n{settings.legal_share_basis}")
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
    d["weights_effective"], d["weights_default"] = discipline_weights(d), default_weights()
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


def score_author(author: dict, works: list[dict], decomp: llm.FieldDecomposition, field_text: str | None = None) -> dict:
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

    apella = db.get_apella_field(author["id"]) if author.get("id") else None
    judgment = llm.judge_match(author, decomp, per_subarea_works, profile_summary(works), apella)
    # Share of all papers in the discipline (cheap model, titles only), for the legal criteria.
    verdicts = llm.classify_papers(field_text or decomp.field_name, works)
    in_field = llm.counted_ids(verdicts)
    core = sum(1 for v in verdicts.values() if v == "core")
    adjacent = sum(1 for v in verdicts.values() if v == "adjacent")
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
        "method": {"model": settings.model_for("judge"), "similarity_backend": backend,
                   "ai_weight": w_ai, "papers_considered": len(works)},
        "legal_inputs": {
            "in_field_publications": len(in_field),
            "in_field_percent": round(100 * len(in_field) / len(works)),
            "core_publications": core, "adjacent_publications": adjacent,
            "same_scientific_field": judgment.same_scientific_field,
            "same_field_reason": judgment.same_field_reason,
            "apella_used": apella or None,
        },
    }


def works_fingerprint(works: list[dict]) -> str:
    return hashlib.sha1("\n".join(sorted(w["id"] for w in works)).encode()).hexdigest()[:16]


def previous_result_valid(prev: dict | None, works: list[dict], fetched_at: float | None) -> bool:
    """A stored result still holds if the discipline text is unchanged (same key, checked by the lookup) and
    the papers are the same: same set of paper ids, or, for results made before ids were recorded,
    scored after the last fetch."""
    if not prev:
        return False
    if prev.get("works_fingerprint"):
        return prev["works_fingerprint"] == works_fingerprint(works)
    return (prev.get("scored_at") or 0) >= (fetched_at or 0)


def assess_one(d: dict, decomp: llm.FieldDecomposition, author_id: str, refetch: bool = False,
               rescore: bool = False) -> tuple[dict, bool]:
    """Score one researcher. refetch: get the papers from OpenAlex again; rescore: run Claude again. By default
    an earlier result is reused while the discipline text and the researcher's papers are unchanged."""
    author, works, cache = load_author_works(author_id, refetch)
    if not rescore:
        prev = db.find_result(d["key"], author_id)
        if previous_result_valid(prev, works, cache["fetched_at"]):
            prev["cache"] = cache  # the paper fetch date may be newer than the scoring
            formal_match_safe(d, db.get_apella_field(author_id))  # cheap, cached; may be new for this subject
            return prev, True
    result = score_author(author, works, decomp, f"{d['title']}\n\n{d['description']}")
    result["cache"] = cache
    result["scored_at"] = time.time()
    result["works_fingerprint"] = works_fingerprint(works)
    formal_match_safe(d, db.get_apella_field(author_id))
    return result, False


# ---------- formal subject (APELLA) match ----------

FORMAL_SAME_FIELD = 60


def formal_text_key(d: dict) -> str:
    raw = f"v2\n{d['title']}\n{d['description']}\n{settings.model_for('formal')}\n{settings.elector_rules()}"
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def formal_match(d: dict, apella: str | None, compute: bool = True) -> dict | None:
    """0-100 match of the APELLA subject to the discipline: 100 for literal identity (no Claude call),
    otherwise Claude's judgment, cached per discipline text and subject. compute=False only reads the cache."""
    if not (apella or "").strip():
        return None
    if legal.literal_identity(apella, d["title"]):
        return {"score": 100, "reason": "Literally identical to the discipline's subject.", "identity": True}
    key, norm = formal_text_key(d), legal.norm_subject(apella)
    hit = db.get_formal_match(d["id"], key, norm)
    if hit or not compute:
        return {**hit, "identity": False} if hit else None
    subs = [{"name": x["name"], "description": x.get("description", "")}
            for x in ((d.get("decomposition") or {}).get("subareas") or [])] if d.get("decomposition_key") == d.get("key") else []
    m = llm.formal_subject_match(d["title"], d["description"], apella, subs)
    score = llm.formal_score(m)
    db.save_formal_match(d["id"], key, norm, score, f"{m.reason} [{m.relation.strip().lower()}, core coverage {m.core_coverage}]")
    return {"score": score, "reason": m.reason, "identity": False}


def formal_match_safe(d: dict, apella: str | None) -> dict | None:
    try:
        return formal_match(d, apella)
    except llm.LLMError:
        return None


def refresh_formal_matches(author_id: str) -> None:
    """After an APELLA edit: score the new subject against every discipline (background)."""
    apella = db.get_apella_field(author_id)
    if apella:
        for d in db.list_disciplines():
            _executor.submit(formal_match_safe, get_discipline(d["id"]), apella)


def default_weights() -> dict:
    w = {"formal": settings.weight_formal, "subareas": settings.weight_subareas, "articles": settings.weight_articles}
    return normalize_weights(w)


def normalize_weights(w: dict) -> dict:
    vals = {k: max(0.0, float(w.get(k) or 0)) for k in ("formal", "subareas", "articles")}
    total = sum(vals.values())
    if total <= 0:
        return {"formal": 1 / 3, "subareas": 1 / 3, "articles": 1 / 3}
    return {k: round(v / total, 4) for k, v in vals.items()}


def discipline_weights(d: dict) -> dict:
    """The discipline's stored balance (the triangle control), or the .env defaults."""
    return normalize_weights(d["weights"]) if d.get("weights") else default_weights()


def combined_scores(formal: dict | None, subareas: float | None, articles: float | None, weights: dict | None = None) -> dict:
    """The three criteria and their weighted mean. A missing criterion is left out of the mean."""
    w = weights or default_weights()
    parts = [(formal["score"] if formal else None, w["formal"]), (subareas, w["subareas"]), (articles, w["articles"])]
    used = [(v, w) for v, w in parts if v is not None and w > 0]
    total = sum(w for _, w in used)
    return {"formal": formal["score"] if formal else None, "formal_reason": formal["reason"] if formal else None,
            "subareas": subareas, "articles": articles,
            "combined": round(sum(v * w for v, w in used) / total, 1) if total else None,
            "formal_missing": formal is None}


# ---------- cost estimate before a ranking ----------

# Rough per-call token sizes, from the prompts (see llm.py); prices per million tokens (input, output).
PRICES = {"claude-opus-5-5": (4.0, 20.0), "claude-sonnet-5-5": (2.0, 10.0), "claude-haiku-5-5": (0.10, 0.50)}
OPENALEX_LIST_CALL = 0.0001   # USD per list request (200 works per page)


def _price(task: str, tokens_in: int, tokens_out: int) -> float:
    pin, pout = PRICES.get(settings.model_for(task), PRICES["claude-opus-5-5"])
    return (tokens_in * pin + tokens_out * pout) / 1e6


def estimate_run(did: int, author_ids: list[str] | None, refetch: bool = False, rescore: bool = False) -> dict:
    """What a ranking would do and roughly cost, without calling anything external."""
    d = get_discipline(did)
    ids = author_ids if author_ids else db.pool_ids()
    n_sub = len((d.get("decomposition") or {}).get("subareas") or []) if d["decomposition_current"] else 5
    to_score, reused, fetches, cost, oa_calls = [], [], 0, 0.0, 0
    for aid in ids:
        author, fetched_at = db.get_author(aid)
        works = db.get_works(aid) if author else []
        stale = refetch or fetched_at is None or (time.time() - fetched_at) / 86400 > settings.cache_max_age_days
        if stale:
            fetches += 1
            n = (author or {}).get("works_count") or len(works) or 100
            oa_calls += 1 + -(-min(n, settings.max_works_per_author) // 200)
        prev = None if rescore else db.find_result(d["key"], aid)
        # After a refetch the papers may change; count it as reused only if nothing would be fetched.
        if not stale and previous_result_valid(prev, works, fetched_at):
            reused.append(aid)
            continue
        to_score.append(aid)
        n_works = len(works) or (author or {}).get("works_count") or 100
        cost += _price("judge", 1500 + int(n_sub * TOP_K_FOR_JUDGE * 380 * 0.7), 400 + n_sub * 250)  # papers sent once (~0.7)
        cost += _price("classify", n_works * 170, n_works * 14)
        cost += _price("formal", 1200, 150)
    if not d["decomposition_current"]:
        cost += _price("decompose", 1500, 1200)
    return {"researchers": len(ids), "to_score": len(to_score), "reused": len(reused), "paper_fetches": fetches,
            "openalex_requests": oa_calls, "openalex_usd": round(oa_calls * OPENALEX_LIST_CALL, 4),
            "claude_usd": round(cost, 2), "decomposition_needed": not d["decomposition_current"],
            "note": "Rough estimate from typical prompt sizes; refetched papers can turn reused results into new scorings."}


# ---------- ranking runs ----------

_executor = ThreadPoolExecutor(max_workers=PARALLEL_ASSESSMENTS)


def start_run(did: int, author_ids: list[str] | None, refetch: bool = False, rescore: bool = False) -> int:
    d = get_discipline(did)
    ids = author_ids if author_ids else db.pool_ids()
    if not ids:
        raise NotFound("No researchers to rank: add some to the pool first.")
    run_id = db.create_run(did, ids)
    threading.Thread(target=_run, args=(run_id, d, ids, refetch, rescore), daemon=True).start()
    return run_id


def _run(run_id: int, d: dict, ids: list[str], refetch: bool, rescore: bool) -> None:
    try:
        db.update_run(run_id, status="analyzing discipline")
        decomp = ensure_decomposition(d)
        db.update_run(run_id, status="running", discipline_key=d["key"])

        def one(aid: str) -> None:
            try:
                result, _ = assess_one(d, decomp, aid, refetch, rescore)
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
    disc = db.get_discipline(run["discipline_id"])
    kinds = db.elector_types(run["discipline_id"]) if disc else {}
    weights = discipline_weights(disc) if disc else None
    for r in ranking:
        r["name"] = names.get(r["author_id"], r["author_id"])
        r["elector_type"] = kinds.get(r["author_id"])
        r["legal"] = legal_for(r, disc, kinds) if disc else None
        if r["status"] == "done" and disc:
            res = r["result"]
            fm = r["legal"]["formal"] if r["legal"] else formal_match(disc, db.get_apella_field(r["author_id"]), compute=False)
            r["scores"] = combined_scores(fm, res["overall_percent"], (res.get("legal_inputs") or {}).get("in_field_percent"), weights)
    ranking.sort(key=lambda r: (r.get("scores") is None, -((r.get("scores") or {}).get("combined") or 0)))
    pending = [{"author_id": a, "name": names[a]} for a in run["author_ids"] if a not in done]

    baseline = None
    bid = run.get("baseline_author_id")
    base_row = next((r for r in ranking if r["author_id"] == bid and r["status"] == "done"), None) if bid else None
    if base_row:
        notes = db.get_baseline_notes(run_id, bid)
        threshold = base_row["overall_percent"]
        for r in ranking:
            r["is_baseline"] = r["author_id"] == bid
            r["above_baseline"] = (r["status"] == "done" and not r["is_baseline"]
                                   and r["overall_percent"] >= threshold)
            if r["above_baseline"] and r["author_id"] in notes:
                r["baseline_justification"] = notes[r["author_id"]]["justification"]
                r["baseline_error"] = notes[r["author_id"]]["error"]
        baseline = {"author_id": bid, "name": base_row["name"], "overall_percent": threshold,
                    "status": run.get("baseline_status"), "error": run.get("baseline_error")}
    return {**{k: run[k] for k in ("id", "discipline_id", "status", "error", "created_at", "finished_at")},
            "total": len(run["author_ids"]), "done": len(done), "ranking": ranking, "pending": pending,
            "baseline": baseline}


def legal_for(result: dict, d: dict, kinds: dict[str, str] | None = None) -> dict | None:
    """Legal path for a scored researcher, using their current APELLA subject, their elector type in this
    discipline and the cached formal-subject match (which decides "same scientific field" when there is one)."""
    li = (result.get("result") or {}).get("legal_inputs")
    if result.get("status", "done") != "done" or not li:
        return None
    aid = result["author_id"]
    apella = db.get_apella_field(aid)
    kind = (kinds if kinds is not None else {aid: db.get_elector_type(d["id"], aid)}).get(aid)
    fm = formal_match(d, apella, compute=False)
    same_field = fm["score"] >= FORMAL_SAME_FIELD if fm else li["same_scientific_field"]
    out = legal.determine(kind, apella, d["title"], li["in_field_publications"], li["in_field_percent"], same_field)
    out["formal"] = fm
    out["core_publications"], out["adjacent_publications"] = li.get("core_publications"), li.get("adjacent_publications")
    out["same_field_reason"] = fm["reason"] if fm else li.get("same_field_reason")
    # The same-field judgment was made with the APELLA subject at scoring time.
    out["stale"] = bool(apella) and fm is None  # formal match not computed yet (new subject or edited discipline)
    return out


# ---------- baseline researcher ----------

BANNED_WORDS = ("baseline", "benchmark", "reference researcher", "reference author")


def _identifying_terms(author: dict) -> list[str]:
    """Words that would identify the baseline researcher in a justification."""
    terms = set()
    for name in [author.get("name") or "", *(author.get("alternative_names") or [])]:
        terms.update(t for t in re.findall(r"[^\W\d_]{3,}", name) if t.lower() not in {"van", "von", "der", "den"})
    return sorted(terms)


def _mentions(text: str, terms: list[str]) -> list[str]:
    low = text.lower()
    hits = [t for t in terms if re.search(rf"\b{re.escape(t.lower())}\b", low)]
    return hits + [w for w in BANNED_WORDS if w in low]


def set_baseline(run_id: int, author_id: str | None) -> dict:
    run = db.get_run(run_id)
    if run is None:
        raise NotFound("Run not found")
    if author_id is None:
        db.update_run(run_id, baseline_author_id=None, baseline_status=None, baseline_error=None)
        return run_report(run_id)
    if not any(r["author_id"] == author_id and r["status"] == "done" for r in run["results"]):
        raise NotFound("That researcher has no score in this ranking")
    if run["status"] not in ("done", "interrupted"):
        raise NotFound("Wait for the ranking to finish before choosing a baseline")
    db.update_run(run_id, baseline_author_id=author_id, baseline_status="running", baseline_error=None)
    threading.Thread(target=_write_baseline_notes, args=(run_id, author_id), daemon=True).start()
    return run_report(run_id)


def _write_baseline_notes(run_id: int, baseline_id: str) -> None:
    try:
        run = db.get_run(run_id)
        results = {r["author_id"]: r["result"] for r in run["results"] if r["status"] == "done"}
        base = results[baseline_id]
        existing = db.get_baseline_notes(run_id, baseline_id)
        todo = [aid for aid, r in results.items()
                if aid != baseline_id and r["overall_percent"] >= base["overall_percent"]
                and not (existing.get(aid) or {}).get("justification")]
        d = db.get_discipline(run["discipline_id"]) or {}
        field_name = ((d.get("decomposition") or {}).get("field_name")) or d.get("title", "")
        standard = {"overall_percent": base["overall_percent"],
                    "subareas": [{"name": s["name"], "score": s["combined_score"]} for s in base["subareas"]]}
        terms = _identifying_terms(base["author"])

        def one(aid: str) -> None:
            cand = results[aid]
            payload = {
                "name": cand["author"].get("name"),
                "institutions": cand["author"].get("institutions"),
                "overall_percent": cand["overall_percent"],
                "assessment": cand["overall_justification"],
                "subareas": [{"name": s["name"], "score": s["combined_score"], "notes": s["justification"],
                              "papers": [f"{e['title']} ({e.get('year')})" for e in s["evidence"]]}
                             for s in cand["subareas"]],
            }
            # Never let the baseline's own name terms be rejected when they are also the candidate's.
            own = set(_identifying_terms(cand["author"]))
            check = [t for t in terms if t not in own]
            try:
                text = llm.relevance_justification(field_name, base["subareas"], payload, standard)
                if _mentions(text, check):
                    text = llm.relevance_justification(field_name, base["subareas"], payload, standard)
                hits = _mentions(text, check)
                if hits:
                    db.save_baseline_note(run_id, baseline_id, aid, None,
                                          "Could not write a justification without referring to the baseline; try again.")
                else:
                    db.save_baseline_note(run_id, baseline_id, aid, text, None)
            except llm.LLMError as e:
                db.save_baseline_note(run_id, baseline_id, aid, None, str(e))

        list(_executor.map(one, todo))
        db.update_run(run_id, baseline_status="done")
    except Exception as e:
        traceback.print_exc()
        db.update_run(run_id, baseline_status="failed", baseline_error=str(e))


def mark_interrupted_runs() -> None:
    """Runs live in this process; any left unfinished by a restart are marked as such."""
    with db.connect() as c:
        c.execute("UPDATE runs SET status = 'interrupted' WHERE status NOT IN ('done', 'failed', 'interrupted')")
        c.execute("UPDATE runs SET baseline_status = 'interrupted' WHERE baseline_status = 'running'")


# ---------- Excel export of a ranking ----------

def export_run_xlsx(run_id: int) -> tuple[bytes, str]:
    """The ranking with the three criteria, the combined score (discipline's balance) and the legal path."""
    import io
    import datetime as dt
    from openpyxl import Workbook
    from openpyxl.styles import Font

    rep = run_report(run_id)
    d = get_discipline(rep["discipline_id"])
    w = discipline_weights(d)
    experts = {e["author_id"] for e in db.list_experts(d["id"])}
    day = lambda t: dt.datetime.fromtimestamp(t).strftime("%Y-%m-%d") if t else ""
    wb = Workbook()
    ws = wb.active
    ws.title = "Ranking"
    ws.append([f"{d['title']}: ranking of {dt.datetime.fromtimestamp(rep['created_at']).strftime('%Y-%m-%d %H:%M')}"])
    ws.append([f"Combined = {round(100 * w['formal'])}% formal title + {round(100 * w['subareas'])}% subarea analysis + "
               f"{round(100 * w['articles'])}% article share (missing criteria left out)"])
    ws.append([])
    head = ["#", "Researcher", "Institution", "ORCID", "OpenAlex ID", "APELLA subject", "Internal/External", "Expert",
            "Combined", "Formal title", "Subarea analysis", "Article share", "Formal title reason",
            "Legal path", "Legal path (Greek)", "Papers in discipline", "Papers fetched", "Scored"]
    ws.append(head)
    for c in ws[4]:
        c.font = Font(bold=True)
    ws["A1"].font = Font(bold=True, size=13)
    rows = [r for r in rep["ranking"] if r["status"] == "done"]
    for i, r in enumerate(rows, 1):
        res, sc, lg = r["result"], r.get("scores") or {}, r.get("legal") or {}
        a = res["author"]
        ws.append([i, a.get("name"), "; ".join(a.get("institutions") or []), a.get("orcid") or "", r["author_id"],
                   db.get_apella_field(r["author_id"]) or "", {"internal": "Internal", "external": "External"}.get(r.get("elector_type"), ""),
                   "Yes" if r["author_id"] in experts else "", sc.get("combined"), sc.get("formal"), sc.get("subareas"),
                   sc.get("articles"), sc.get("formal_reason") or "", lg.get("label", ""), lg.get("label_el", ""),
                   lg.get("in_field_publications"), day((res.get("cache") or {}).get("fetched_at")), day(res.get("scored_at"))])
    for col, width in zip("ABCDEFGHIJKLMNOPQR", (4, 28, 30, 20, 13, 34, 12, 8, 10, 10, 10, 10, 50, 40, 40, 10, 12, 12)):
        ws.column_dimensions[col].width = width
    ws.freeze_panes = "C5"
    buf = io.BytesIO()
    wb.save(buf)
    name = re.sub(r"[^\w\- ]+", "", d["title"])[:60].strip() or "ranking"
    return buf.getvalue(), f"{name} - ranking {run_id}.xlsx"
