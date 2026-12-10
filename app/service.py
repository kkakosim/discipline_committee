"""Business logic: researcher pool, discipline subareas, scoring and ranking runs."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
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
    # Results are reused only while the text, score blend and rules are unchanged. The judge model is recorded in
    # each result instead (tiered scoring mixes models); settings.claude_model stays in the key only so that keys
    # made before tiering still match.
    raw = (f"{d['title']}\n{d['description']}\n{settings.claude_model}\n{settings.ai_weight}\n"
           f"{hashlib.sha1(settings.elector_rules().encode()).hexdigest()}\n{settings.legal_share_basis}")
    if d.get("subareas_manual"):  # subareas set by hand are part of what a result depends on
        raw += "\nmanual:" + json.dumps(d["subareas_manual"], sort_keys=True, ensure_ascii=False)
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def ensure_decomposition(d: dict) -> llm.FieldDecomposition:
    """Subareas for the discipline's current text; re-generated only after an edit."""
    key = discipline_key(d)
    if d.get("subareas_manual"):
        decomp = llm.FieldDecomposition.model_validate(d["subareas_manual"])
        if d.get("decomposition_key") != key:
            db.save_decomposition(d["id"], key, decomp.model_dump())
        return decomp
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


MAX_SUBAREAS = 15


def set_subareas(did: int, subareas: list[dict] | None) -> dict:
    """Subareas entered by hand (name, description, importance weight, keywords), or None to go back to the ones
    Claude generates from the text. Weights are relative (any scale); empty or zero everywhere means equal."""
    d = get_discipline(did)
    if subareas is None:
        db.set_manual_subareas(did, None)
        return get_discipline(did)
    rows, seen = [], set()
    for s in subareas:
        name = (s.get("name") or "").strip()
        if not name:
            continue
        if name.lower() in seen:
            raise NotFound(f"Two subareas are called “{name}”: names must differ.")
        seen.add(name.lower())
        kw = s.get("keywords") or []
        if isinstance(kw, str):
            kw = [k.strip() for k in kw.split(",")]
        rows.append({"name": name, "description": (s.get("description") or "").strip() or name,
                     "weight": max(0.0, float(s.get("weight") or 0)), "keywords": [k for k in kw if k][:12]})
    if not rows:
        raise NotFound("Enter at least one subarea.")
    if len(rows) > MAX_SUBAREAS:
        raise NotFound(f"At most {MAX_SUBAREAS} subareas.")
    total = sum(r["weight"] for r in rows)
    for r in rows:
        r["weight"] = round(r["weight"] / total, 4) if total else round(1 / len(rows), 4)
    db.set_manual_subareas(did, {"field_name": d["title"], "subareas": rows})
    return get_discipline(did)


def suggest_subarea(did: int, name: str, description: str, keywords: list[str] | str, others: list[str]) -> dict:
    """The cheap model proposes a description and keywords for one subarea (the user accepts or edits them)."""
    d = get_discipline(did)
    if isinstance(keywords, str):
        keywords = [k.strip() for k in keywords.split(",") if k.strip()]
    if not (name or description or keywords):
        raise NotFound("Type at least a name for the subarea.")
    s = llm.suggest_subarea(d["title"], d["description"], [o for o in others if o and o != name], name or "",
                            description or "", keywords)
    return {"name": s.name.strip() or name, "description": s.description.strip(),
            "keywords": [k.strip() for k in s.keywords if k.strip()][:12]}


def check_subareas(did: int, subareas: list[dict]) -> dict:
    """The cheap model flags overlapping subareas and topics of the description that no subarea covers."""
    d = get_discipline(did)
    rows = [{"name": (s.get("name") or "").strip(), "description": (s.get("description") or "").strip(),
             "keywords": s.get("keywords") or []} for s in subareas if (s.get("name") or "").strip()]
    if not rows:
        raise NotFound("Enter at least one subarea.")
    names = {r["name"] for r in rows}
    r = llm.check_subareas(d["title"], d["description"], rows)
    return {"overlaps": [o.model_dump() for o in r.overlaps if o.first in names and o.second in names and o.first != o.second],
            "missing": [m.model_dump() for m in r.missing], "note": r.note}


def get_discipline(did: int) -> dict:
    d = db.get_discipline(did)
    if d is None:
        raise NotFound("Discipline not found")
    d["key"] = discipline_key(d)
    d["decomposition_current"] = d.get("decomposition_key") == d["key"]
    d["weights_effective"], d["weights_default"] = discipline_weights(d), default_weights()
    d["subagg_effective"], d["subagg_default"] = discipline_subagg(d), default_subagg()
    d["identity_mode_effective"], d["identity_mode_default"] = identity_mode(d), settings.identity_mode
    d["legal_basis_effective"], d["legal_basis_default"] = legal_basis(d), settings.legal_share_basis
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


def prepare_scoring(author: dict, works: list[dict], decomp: llm.FieldDecomposition, field_text: str | None = None) -> dict:
    """Similarity scores and the Claude requests (judge + paper classification) for one researcher."""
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
    return {
        "sim_scores": sim_scores, "backend": backend, "apella": apella,
        # Compact list of the papers the judge saw per subarea, kept for a later review.
        "digest": {k: [[w["id"], w["title"], w.get("year")] for w in v] for k, v in per_subarea_works.items()},
        "judge": llm.judge_request(author, decomp, per_subarea_works, profile_summary(works), apella),
        # Share of all papers in the discipline (cheap model), for the legal criteria.
        "classify": llm.classify_requests(field_text or decomp.field_name, works),
    }


def finish_scoring(author: dict, works: list[dict], decomp: llm.FieldDecomposition, prep: dict,
                   judgment: llm.MatchJudgment, verdicts: dict[str, str]) -> dict:
    in_field = llm.counted_ids(verdicts)
    core = sum(1 for v in verdicts.values() if v == "core")
    adjacent = sum(1 for v in verdicts.values() if v == "adjacent")
    sim_scores = prep["sim_scores"]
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
        "method": {"model": prep["judge"]["model"], "similarity_backend": prep["backend"],
                   "ai_weight": w_ai, "papers_considered": len(works)},
        "digest": prep["digest"],
        "legal_inputs": {
            "in_field_publications": len(in_field),
            # Papers the classifier could not judge are left out of the shares (not counted as outside).
            "in_field_percent": round(100 * len(in_field) / (len(verdicts) or len(works))),
            "classified_publications": len(verdicts),
            "unclassified_publications": len(works) - len(verdicts),
            "core_publications": core, "adjacent_publications": adjacent,
            "same_scientific_field": judgment.same_scientific_field,
            "same_field_reason": judgment.same_field_reason,
            "apella_used": prep["apella"] or None,
        },
    }


def score_author(author: dict, works: list[dict], decomp: llm.FieldDecomposition, field_text: str | None = None) -> dict:
    prep = prepare_scoring(author, works, decomp, field_text)
    judgment = llm.call(prep["judge"], "judge", llm.MatchJudgment)
    verdicts = llm.classify_papers(field_text or decomp.field_name, works)
    return finish_scoring(author, works, decomp, prep, judgment, verdicts)


# ---------- review of selected scorings by the stronger model ----------

def reviewed(result: dict) -> bool:
    """Already checked by the review model, or scored by it in the first place (e.g. older Opus-only results)."""
    rm = settings.model_for("review")
    return bool(result.get("review")) or (result.get("method") or {}).get("model") == rm


def select_for_review(d: dict, results: dict[str, dict]) -> dict[str, list[str]]:
    """Which scorings of a ranking the review model checks (REVIEW_MODE), with the reasons.
    results: author id -> result."""
    mode = settings.review_mode
    if mode == "off" or (mode != "all" and settings.model_for("review") == settings.model_for("judge")):
        return {}
    todo = {aid: r for aid, r in results.items() if not reviewed(r)}
    if mode == "all":
        return {aid: ["all scorings are reviewed (REVIEW_MODE=all)"] for aid in todo}
    weights = discipline_weights(d)
    formal = {aid: formal_match(d, db.get_apella_field(aid), compute=False) for aid in results}
    agg = discipline_subagg(d)
    combined = {aid: combined_scores(formal[aid], subarea_criterion(r, agg), article_shares(r, agg)["criterion"],
                                     weights)["combined"] or 0 for aid, r in results.items()}
    top = set(sorted(combined, key=lambda a: -combined[a])[: max(0, settings.review_top_n)])
    picked: dict[str, list[str]] = {}
    for aid, r in todo.items():
        li = r.get("legal_inputs") or {}
        why = []
        if aid in top:
            why.append(f"in the top {settings.review_top_n} of the ranking")
        if abs(r["overall_percent"] - settings.review_threshold) <= settings.review_band:
            why.append(f"subarea score within {settings.review_band:g} points of {settings.review_threshold:g}%")
        # Without a formal-title match, the judge's same-field verdict decides the external path once the record
        # is extensive enough.
        subs = r.get("subareas") or []
        zeros = sum(1 for x in subs if x["ai_score"] <= 5 and x["similarity_score"] >= 30)
        if subs and zeros * 2 >= len(subs):
            why.append("scores look implausibly low against the papers' similarity")
        if formal[aid] is None and (li.get("in_field_publications") or 0) >= settings.extensive_min_papers:
            why.append("no APELLA subject: the same-field verdict decides the legal path")
        if why:
            picked[aid] = why
    return picked


def review_params(d: dict, aid: str, result: dict) -> dict:
    author = result["author"]
    works = db.get_works(aid)
    digest = result.get("digest") or {r["name"]: [[e["id"], e["title"], e.get("year")] for e in r.get("evidence", [])]
                                      for r in result["subareas"]}
    return llm.review_request(author, d.get("decomposition") or {}, result, digest, profile_summary(works) if works else {},
                              db.get_apella_field(aid))


def apply_review(result: dict, rv: llm.ReviewJudgment, model: str, reasons: list[str] | None = None) -> dict:
    """Replace the judge's scores and texts with the reviewed ones; keep the first pass for comparison."""
    known = {i for v in (result.get("digest") or {}).values() for i, *_ in v}
    known |= {e["id"] for r in result["subareas"] for e in r.get("evidence", [])}
    titles = {i: (t, y) for v in (result.get("digest") or {}).values() for i, t, y in v}
    for r in result["subareas"]:
        for e in r.get("evidence", []):
            titles.setdefault(e["id"], (e["title"], e.get("year")))
    by_name = {j.name.strip().lower(): j for j in rv.changed_subareas}
    first = {"model": result["method"]["model"], "overall_percent": result["overall_percent"],
             "subareas": {r["name"]: r["ai_score"] for r in result["subareas"]},
             "same_scientific_field": (result.get("legal_inputs") or {}).get("same_scientific_field")}
    w_ai = result["method"].get("ai_weight", settings.ai_weight)
    overall = 0.0
    for r in result["subareas"]:
        j = by_name.get(r["name"].strip().lower())
        if j:
            r["ai_score"] = max(0, min(100, j.score))
            r["justification"] = j.justification
            ev = [e for e in j.evidence_work_ids if e in known][:5]
            if ev:
                r["evidence"] = [{"id": e, "title": titles[e][0], "year": titles[e][1]} for e in ev]
            r["combined_score"] = round(w_ai * r["ai_score"] + (1 - w_ai) * r["similarity_score"], 1)
        overall += r["weight"] * r["combined_score"]
    result["overall_percent"] = round(overall, 1)
    if rv.overall_justification.strip():
        result["overall_justification"] = rv.overall_justification
    li = result.setdefault("legal_inputs", {})
    if rv.same_scientific_field != li.get("same_scientific_field") or rv.same_field_reason.strip():
        li["same_scientific_field"] = rv.same_scientific_field
        if rv.same_field_reason.strip():
            li["same_field_reason"] = rv.same_field_reason
    result["review"] = {"model": model, "note": rv.review_note, "first_pass": first, "reviewed_at": time.time(),
                        "reasons": reasons or []}
    result.pop("review_error", None)
    return result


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

FORMAL_SAME_FIELD = 60  # default only; the live value is settings.formal_same_field


def formal_text_key(d: dict) -> str:
    raw = f"v2\n{d['title']}\n{d['description']}\n{settings.model_for('formal')}\n{settings.elector_rules()}"
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def formal_match(d: dict, apella: str | None, compute: bool = True) -> dict | None:
    """0-100 match of the APELLA subject to the discipline: 100 for literal identity (no Claude call),
    otherwise Claude's judgment, cached per discipline text and subject. compute=False only reads the cache."""
    if not (apella or "").strip():
        return None
    if legal.literal_identity(apella, d["title"]):
        return {"score": 100, "reason": "Literally identical to the discipline's subject.", "identity": True, "same_title": True}
    key, norm = formal_text_key(d), legal.norm_subject(apella)
    hit = db.get_formal_match(d["id"], key, norm)
    if hit and compute and hit["same_title"] is None and hit["score"] >= NEAR_IDENTITY_MIN:
        hit["same_title"] = check_same_title(d, apella, key, norm)
    if hit and compute and hit["parent"] is None and PARENT_MIN <= hit["score"] < settings.formal_same_field:
        hit["parent"] = check_parent(d, apella, key, norm)
    if hit or not compute:
        return {**hit, "identity": False, "apella": apella} if hit else None
    subs = [{"name": x["name"], "description": x.get("description", "")}
            for x in ((d.get("decomposition") or {}).get("subareas") or [])] if d.get("decomposition_key") == d.get("key") else []
    m = llm.formal_subject_match(d["title"], d["description"], apella, subs)
    score = llm.formal_score(m)
    db.save_formal_match(d["id"], key, norm, score, f"{m.reason} [{m.relation.strip().lower()}, core coverage {m.core_coverage}]")
    same = check_same_title(d, apella, key, norm) if score >= NEAR_IDENTITY_MIN else False
    if same is False and score < NEAR_IDENTITY_MIN:
        db.set_formal_same_title(d["id"], key, norm, False)
    parent = check_parent(d, apella, key, norm) if PARENT_MIN <= score < settings.formal_same_field else None
    return {"score": score, "reason": m.reason, "identity": False, "same_title": same, "parent": parent, "apella": apella}


def check_parent(d: dict, apella: str, key: str, norm: str) -> bool | None:
    """Is the subject a broader one that contains the discipline (e.g. "Chemical Engineering")? Such a subject counts as
    the same scientific field for external electors (Kosta, 2026-12-09). Asked only below the same-field score."""
    ruling = _ruling(db.subject_rulings(d["id"]), apella)
    known = ruling.get("decision") if ruling.get("decision") is not None else ruling.get("ai_parent")
    if known is not None:  # decided by the committee, or already answered for this discipline: no new call
        db.set_formal_parent(d["id"], key, norm, known)
        return known
    try:
        r = llm.parent_subject(d["title"], d["description"], apella)
    except llm.LLMError:
        return None
    db.set_formal_parent(d["id"], key, norm, r.contains_discipline)
    db.set_subject_ai(d["id"], legal.subject_key(apella), r.contains_discipline, r.reason)
    return r.contains_discipline


def _ruling(rulings: dict, apella: str | None) -> dict:
    """The discipline's stored answer for a subject (by the loose key; older rows by the strict one)."""
    return rulings.get(legal.subject_key(apella)) or rulings.get(legal.norm_subject(apella)) or {}


def discipline_subjects(did: int) -> list[dict]:
    """The grey-zone APELLA subjects of the pool for this discipline (formal score 30-59: same branch, not the same
    field), with the AI's answer to "does it contain the discipline?" and the committee's ruling."""
    d = get_discipline(did)
    rulings, key = db.subject_rulings(did), formal_text_key(d)
    by_norm: dict[str, dict] = {}
    for a in db.list_pool():
        ap = (a.get("apella_field") or "").strip()
        if not ap:
            continue
        sk = legal.subject_key(ap)
        row = by_norm.setdefault(sk, {"apella_norm": sk, "subject": ap, "researchers": [], "norms": set()})
        row["researchers"].append(a.get("name") or a["id"])
        row["norms"].add(legal.norm_subject(ap))
    out = []
    for sk, row in by_norm.items():
        fms = [f for f in (db.get_formal_match(did, key, n) for n in row.pop("norms")) if f]
        fm = max(fms, key=lambda f: f["score"]) if fms else None
        ru = _ruling(rulings, row["subject"])
        if not ru and not (fm and PARENT_MIN <= fm["score"] < settings.formal_same_field):
            continue
        answers = {f["parent"] for f in fms if f.get("parent") is not None}
        if len(answers) > 1:  # the spellings got different answers: the committee decides
            ru = {**ru, "ai_parent": None, "ai_reason": "The AI answered differently for the different spellings of this "
                                                       "subject: please decide (it then applies to all of them)."}
        elif ru.get("ai_parent") is None and answers:  # answered before this list existed
            db.set_subject_ai(did, sk, answers.pop(), None)
            ru = _ruling(db.subject_rulings(did), row["subject"])
        out.append({**row, "formal": fm["score"] if fm else None, "ai_parent": ru.get("ai_parent"),
                    "ai_reason": ru.get("ai_reason"), "decision": ru.get("decision")})
    # Open AI "yes" answers first: they change verdicts until the committee confirms or rejects them.
    return sorted(out, key=lambda r: (r["decision"] is not None, r["ai_parent"] is not True, -(r["formal"] or 0)))


def set_subject_decision(did: int, apella_norm: str, decision: bool | None) -> None:
    get_discipline(did)
    db.set_subject_decision(did, apella_norm, decision)


_parent_pending: set = set()


def backfill_parent_checks(d: dict, apellas: list[str]) -> None:
    """Ask the broader-subject question for cached formal matches made before it existed (in the background)."""
    todo = []
    key = formal_text_key(d)
    for a in dict.fromkeys(x for x in apellas if x):
        tag = (d["id"], key, legal.norm_subject(a))
        if tag not in _parent_pending:
            _parent_pending.add(tag)
            todo.append((a, tag))

    def run():
        for a, tag in todo:
            try:
                fm = db.get_formal_match(d["id"], key, tag[2])
                if fm and fm["parent"] is None and PARENT_MIN <= fm["score"] < settings.formal_same_field:
                    check_parent(d, a, key, tag[2])
            finally:
                _parent_pending.discard(tag)
    if todo:
        _executor.submit(run)


def legal_basis(d: dict) -> str:
    """Which papers count for the legal 50% test and the extensive record: core, or broad (core + adjacent)."""
    b = (d.get("legal_basis") or settings.legal_share_basis or "broad").lower()
    return b if b in ("core", "broad") else "broad"


def set_legal_basis(did: int, basis: str | None) -> dict:
    if basis is not None and basis not in ("core", "broad"):
        raise NotFound(f"Unknown basis: {basis}")
    get_discipline(did)
    db.set_legal_basis(did, basis)
    return get_discipline(did)


def legal_counts(d: dict, stats: dict, total: int | None) -> tuple[int | None, float | None]:
    """Papers in the subject and their share under the discipline's basis, from the stored core/adjacent counts
    (older results without them keep their stored numbers)."""
    core, adj = stats.get("core_publications"), stats.get("adjacent_publications")
    if core is None:
        return stats.get("in_field_publications"), stats.get("in_field_percent")
    n = core + ((adj or 0) if legal_basis(d) == "broad" else 0)
    denom = stats.get("classified_publications") or total or 0
    return n, (round(100 * n / denom) if denom else stats.get("in_field_percent"))


def same_field_for(d: dict, aid: str, fm: dict | None, fallback: bool | None,
                   overrides: dict | None = None) -> tuple[bool | None, str, str | None]:
    """Same scientific field for the legal test: (value, basis, note). The committee's override wins; then the formal
    match (score >= FORMAL_SAME_FIELD, or a broader subject that contains the discipline); without an APELLA subject,
    the judge's reading of the work."""
    ov = (overrides if overrides is not None else db.same_field_overrides(d["id"])).get(aid)
    if ov:
        return ov["value"], "manual", ov["note"]
    if fm:
        if fm["score"] >= settings.formal_same_field:
            return True, "formal", None
        ru = _ruling(db.subject_rulings(d["id"]), fm.get("apella")) if fm.get("apella") else None
        if ru and ru.get("decision") is not None:
            return ru["decision"], "parent_confirmed" if ru["decision"] else "parent_rejected", None
        if fm.get("parent"):
            return True, "parent", None
        return False, "formal", None
    return fallback, "work", None


NEAR_IDENTITY_MIN = 85   # formal score of "the same subject in other words"
PARENT_MIN = 30          # below: a different branch, never a parent subject
IDENTITY_MODES = ("literal", "translation", "near")


def check_same_title(d: dict, apella: str, key: str, norm: str) -> bool | None:
    """Is the subject the discipline title itself, e.g. translated? Asked only for near-identical subjects."""
    try:
        same = llm.title_identity(d["title"], apella).same_title
    except llm.LLMError:
        return None
    db.set_formal_same_title(d["id"], key, norm, same)
    return same


def identity_mode(d: dict) -> str:
    m = (d.get("identity_mode") or settings.identity_mode or "literal").lower()
    return m if m in IDENTITY_MODES else "literal"


def identity_basis(d: dict, apella: str | None, fm: dict | None) -> str | None:
    """Why the subject counts as identical to the title under the discipline's rule, or None."""
    if legal.literal_identity(apella, d["title"]):
        return "literal"
    mode = identity_mode(d)
    if not fm or mode == "literal":
        return None
    if fm.get("same_title"):
        return "translation"
    if mode == "near" and fm["score"] >= NEAR_IDENTITY_MIN:
        return "near"
    return None


def set_identity_mode(did: int, mode: str | None) -> dict:
    """Store the discipline's identity rule (None: the .env default) and check the near-identical subjects of the
    pool in the background (a short question each, only for subjects scored as the same subject)."""
    if mode is not None and mode not in IDENTITY_MODES:
        raise NotFound(f"Unknown identity rule: {mode}")
    get_discipline(did)
    db.set_identity_mode(did, mode)
    d = get_discipline(did)
    if identity_mode(d) != "literal":
        _executor.submit(check_pool_titles, d)
    return d


def check_pool_titles(d: dict) -> None:
    for a in db.list_pool():
        apella = a.get("apella_field")
        if apella:
            try:
                formal_match(d, apella)
            except llm.LLMError:
                pass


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


def default_subagg() -> dict:
    return {"peak_k": max(1, settings.subarea_peak_k), "peak_share": settings.subarea_peak_share,
            "adjacent_weight": settings.article_adjacent_weight}


def discipline_subagg(d: dict) -> dict:
    """How the subarea scores become the subarea criterion, for this discipline (or the .env default)."""
    a = d.get("subagg") or {}
    return {"peak_k": max(1, int(a.get("peak_k", settings.subarea_peak_k))),
            "peak_share": min(1.0, max(0.0, float(a.get("peak_share", settings.subarea_peak_share)))),
            "adjacent_weight": min(1.0, max(0.0, float(a.get("adjacent_weight", settings.article_adjacent_weight))))}


def subarea_criterion(result: dict, agg: dict | None = None) -> float | None:
    """peak_share × mean of the best peak_k subarea scores + (1 - peak_share) × the weighted mean (overall_percent)."""
    if not result or result.get("overall_percent") is None:
        return None
    agg = agg or default_subagg()
    vals = sorted((s["combined_score"] for s in result.get("subareas") or []), reverse=True)
    if not vals or agg["peak_share"] <= 0:
        return result["overall_percent"]
    # At most all but one subarea count as "best" (else it is just an unweighted mean), and peaks can only
    # raise the criterion, never pull it below the weighted mean.
    top = vals[: min(agg["peak_k"], max(1, len(vals) - 1))]
    blend = agg["peak_share"] * sum(top) / len(top) + (1 - agg["peak_share"]) * result["overall_percent"]
    return round(max(blend, result["overall_percent"]), 1)


def article_shares(result: dict, agg: dict | None = None) -> dict:
    """Paper counts and the article-share criterion: (core + adjacent_weight × adjacent) / all papers."""
    li = result.get("legal_inputs") or {}
    n = li.get("classified_publications") or (result.get("method") or {}).get("papers_considered") or 0
    core, adj = li.get("core_publications"), li.get("adjacent_publications") or 0
    a = (agg or default_subagg())["adjacent_weight"]
    if not n or core is None:  # results from before the counts were kept
        return {"criterion": li.get("in_field_percent"), "core_n": None, "adjacent_n": None, "papers_n": n or None,
                "core": None, "broad": li.get("in_field_percent")}
    return {"criterion": round(100 * (core + a * adj) / n, 1), "core_n": core, "adjacent_n": adj, "papers_n": n,
            "core": round(100 * core / n), "broad": round(100 * (core + adj) / n)}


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


def _price(task: str, tokens_in: int, tokens_out: int, model: str | None = None) -> float:
    pin, pout = PRICES.get(model or settings.model_for(task), PRICES["claude-opus-5-5"])
    return (tokens_in * pin + tokens_out * pout) / 1e6


def _judge_tokens(n_sub: int) -> tuple[int, int]:
    return 1500 + int(n_sub * TOP_K_FOR_JUDGE * 380 * 0.7), 400 + n_sub * 250  # papers sent once (~0.7)


def _review_tokens(n_sub: int) -> tuple[int, int]:
    # rules + profile + titles of the papers per subarea + the first assessment; no abstracts
    # measured 2026-12-09 at ~$0.075 with full rewrites; changed subareas only should roughly halve the output
    return 3500 + n_sub * (TOP_K_FOR_JUDGE * 40 + 250), 900 + n_sub * 120


def tier_costs(n_sub: int, n_works: int = 100) -> dict:
    """Claude cost per newly scored researcher for the three set-ups (direct calls; a batch halves each)."""
    ji, jo = _judge_tokens(n_sub)
    ri, ro = _review_tokens(n_sub)
    rest = _price("classify", n_works * 170, n_works * 14) + _price("formal", 1200, 150)
    opus, sonnet = "claude-opus-5-5", "claude-sonnet-5-5"
    return {"opus_only": round(_price("judge", ji, jo, opus) + rest, 3),
            "sonnet_only": round(_price("judge", ji, jo, sonnet) + rest, 3),
            "review_one": round(_price("review", ri, ro, opus), 3),
            "rest": round(rest, 3)}


def estimate_run(did: int, author_ids: list[str] | None, refetch: bool = False, rescore: bool = False,
                 batch: bool = False, scope: str | None = None) -> dict:
    """What a ranking would do and roughly cost, without calling anything external."""
    d = get_discipline(did)
    ids = run_scope(did, author_ids, scope)
    n_sub = len((d.get("decomposition") or {}).get("subareas") or []) if d["decomposition_current"] else 5
    to_score, reused, fetches, cost, oa_calls = [], [], 0, 0.0, 0
    reused_results: dict[str, dict] = {}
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
            reused_results[aid] = prev
            continue
        to_score.append(aid)
        n_works = len(works) or (author or {}).get("works_count") or 100
        cost += _price("judge", *_judge_tokens(n_sub))
        cost += _price("classify", n_works * 170, n_works * 14)
        cost += _price("formal", 1200, 150)
    if not d["decomposition_current"]:
        cost += _price("decompose", 1500, 1200)
    # Reviews: known for reused results; for new scorings their number depends on the scores, so estimate it.
    mode = settings.review_mode
    n_review = len(select_for_review(d, reused_results)) if reused_results else 0
    if to_score and not (mode == "off" or (mode != "all" and settings.model_for("review") == settings.model_for("judge"))):
        n_review += len(to_score) if mode == "all" else min(len(to_score), settings.review_top_n + round(0.25 * len(to_score)))
    review_cost = n_review * _price("review", *_review_tokens(n_sub))
    total = cost + review_cost
    if batch:
        total /= 2
    return {"researchers": len(ids), "to_score": len(to_score), "reused": len(reused), "paper_fetches": fetches,
            "openalex_requests": oa_calls, "openalex_usd": round(oa_calls * OPENALEX_LIST_CALL, 4),
            "claude_usd": round(total, 2), "decomposition_needed": not d["decomposition_current"],
            "reviews": n_review, "review_usd": round(review_cost / (2 if batch else 1), 2), "batch": batch,
            "judge_model": settings.model_for("judge"), "review_model": settings.model_for("review"),
            "review_mode": mode, "per_researcher": tier_costs(n_sub),
            "note": "Rough estimate from typical prompt sizes; the number of reviews depends on the scores; "
                    "refetched papers can turn reused results into new scorings."}


# ---------- ranking runs ----------

_executor = ThreadPoolExecutor(max_workers=PARALLEL_ASSESSMENTS)


BATCH_POLL_SECONDS = 60


def shortlist_ids(did: int) -> list[str] | None:
    """The discipline's confirmed shortlist (researchers still in the pool), or None."""
    sl = (db.get_screen(did) or {}).get("shortlist")
    if not sl:
        return None
    pool = set(db.pool_ids())
    return [a for a in sl["author_ids"] if a in pool]


def run_scope(did: int, author_ids: list[str] | None, scope: str | None = None) -> list[str]:
    """Who a ranking covers: the researchers chosen; scope "last_run": those of the discipline's latest ranking;
    else the confirmed shortlist, else the whole pool while it is small. A large pool must be screened first, so
    re-scoring never runs over the whole pool by accident."""
    if author_ids:
        return author_ids
    if scope == "last_run":
        runs = db.list_runs(did, 1)
        if not runs:
            raise NotFound("This discipline has no ranking yet.")
        pool = set(db.pool_ids())
        ids = [a for a in db.get_run(runs[0]["id"])["author_ids"] if a in pool]
        if not ids:
            raise NotFound("None of the researchers of the latest ranking is still in the pool.")
        return ids
    sl = shortlist_ids(did)
    if sl is not None:
        if not sl:
            raise NotFound("The shortlist is empty: tick researchers in the screening and confirm it.")
        return sl
    pool = db.pool_ids()
    if not pool:
        raise NotFound("No researchers to rank: add some to the pool first.")
    if len(pool) > settings.screen_required_above:
        raise NotFound(f"The pool has {len(pool)} researchers: screen it and confirm a shortlist first "
                       f"(required above {settings.screen_required_above}), or select researchers.")
    return pool


def start_run(did: int, author_ids: list[str] | None, refetch: bool = False, rescore: bool = False,
              batch: bool = False, scope: str | None = None) -> int:
    d = get_discipline(did)
    ids = run_scope(did, author_ids, scope)
    run_id = db.create_run(did, ids)
    db.update_run(run_id, options_json=json.dumps({"refetch": refetch, "rescore": rescore, "batch": batch}))
    target = _run_batch if batch else _run
    threading.Thread(target=target, args=(run_id, d, ids, refetch, rescore), daemon=True).start()
    return run_id


RUN_FINISHED = ("done", "failed", "interrupted")


def _extendable_run(run_id: int) -> tuple[dict, dict]:
    run = db.get_run(run_id)
    if run is None:
        raise NotFound("Ranking not found")
    if run["status"] not in RUN_FINISHED:
        raise NotFound("This ranking is still running: wait until it ends.")
    d = get_discipline(run["discipline_id"])
    if run.get("discipline_key") and run["discipline_key"] != d["key"]:
        raise NotFound("The discipline text changed since this ranking: start a new ranking instead.")
    return run, d


def add_to_run(run_id: int, author_ids: list[str], refetch: bool = False, rescore: bool = False) -> int:
    """Score researchers into an existing ranking (replacing their rows there) instead of starting a new one."""
    run, d = _extendable_run(run_id)
    ids = list(dict.fromkeys(author_ids))
    if not ids:
        raise NotFound("No researchers to add.")
    context = {r["author_id"]: r["result"] for r in run["results"]
               if r["status"] == "done" and r["result"] and r["author_id"] not in ids}
    db.delete_run_results(run_id, ids)
    db.update_run(run_id, status="queued", error=None, finished_at=None,
                  author_ids_json=json.dumps(run["author_ids"] + [a for a in ids if a not in run["author_ids"]]))
    threading.Thread(target=_run, args=(run_id, d, ids, refetch, rescore, context), daemon=True).start()
    return run_id


def failed_in_run(run: dict) -> list[str]:
    """Researchers of a ranking that failed or were never scored (e.g. after a restart)."""
    ok = {r["author_id"] for r in run["results"] if r["status"] == "done"}
    return [a for a in run["author_ids"] if a not in ok]


def retry_failed(run_id: int) -> int:
    run, _ = _extendable_run(run_id)
    ids = failed_in_run(run)
    if not ids:
        raise NotFound("Nothing to retry: every researcher of this ranking was scored.")
    return add_to_run(run_id, ids)


def delete_run(run_id: int) -> None:
    run = db.get_run(run_id)
    if run is None:
        raise NotFound("Ranking not found")
    if run["status"] not in RUN_FINISHED:
        raise NotFound("This ranking is still running: wait until it ends.")
    db.delete_run(run_id)


def merge_runs(into: int, other: int) -> None:
    if into == other:
        raise NotFound("Choose a different ranking to merge.")
    a, d = _extendable_run(into)
    b = db.get_run(other)
    if b is None or b["discipline_id"] != a["discipline_id"]:
        raise NotFound("That ranking is not of this discipline.")
    if b["status"] not in RUN_FINISHED:
        raise NotFound("That ranking is still running.")
    if b.get("discipline_key") != a.get("discipline_key"):
        raise NotFound("The two rankings used different versions of the discipline text: they can't be merged.")
    db.merge_run(into, other)


def _save_error(run_id: int, d: dict, aid: str, e: Exception) -> None:
    if isinstance(e, (openalex.OpenAlexError, llm.LLMError, NotFound)):
        db.save_result(run_id, d["id"], d["key"], aid, None, str(e))
    else:  # keep the run going; record the failure
        traceback.print_exception(e)
        db.save_result(run_id, d["id"], d["key"], aid, None, f"Unexpected error: {e}")


def _run(run_id: int, d: dict, ids: list[str], refetch: bool, rescore: bool, context: dict | None = None) -> None:
    """context: results already in the ranking (when researchers are added to it), so that the second check
    picks the top of the whole ranking; only the researchers scored now are reviewed."""
    try:
        db.update_run(run_id, status="analyzing discipline")
        decomp = ensure_decomposition(d)
        d = get_discipline(d["id"])  # with the decomposition
        db.update_run(run_id, status="running", discipline_key=d["key"])
        results: dict[str, dict] = {}

        def one(aid: str) -> None:
            try:
                result, _ = assess_one(d, decomp, aid, refetch, rescore)
                db.save_result(run_id, d["id"], d["key"], aid, result, None)
                results[aid] = result
            except Exception as e:
                _save_error(run_id, d, aid, e)

        list(_executor.map(one, ids))
        picks = {a: why for a, why in select_for_review(d, {**(context or {}), **results}).items() if a in results}
        if picks:
            db.update_run(run_id, status=f"reviewing {len(picks)}")
            model = settings.model_for("review")

            def rev(aid: str) -> None:
                r = results[aid]
                try:
                    rv = llm.call(review_params(d, aid, r), "review", llm.ReviewJudgment)
                    apply_review(r, rv, model, picks[aid])
                except llm.LLMError as e:
                    r["review_error"] = str(e)  # the first-pass scoring stands
                db.update_result(run_id, aid, r)

            list(_executor.map(rev, picks))
        db.update_run(run_id, status="done", finished_at=time.time())
    except Exception as e:
        traceback.print_exc()
        db.update_run(run_id, status="failed", error=str(e), finished_at=time.time())


# ---------- overnight rankings through the Message Batches API (half price) ----------

def _run_batch(run_id: int, d: dict, ids: list[str], refetch: bool, rescore: bool) -> None:
    """Prepare everything locally, send all Claude requests as one batch, and finish when it ends."""
    try:
        db.update_run(run_id, status="analyzing discipline")
        decomp = ensure_decomposition(d)
        d = get_discipline(d["id"])
        db.update_run(run_id, status="preparing batch", discipline_key=d["key"])
        field_text = f"{d['title']}\n\n{d['description']}"
        requests: dict[str, dict] = {}
        state: dict[str, dict] = {}
        for aid in ids:
            try:
                author, works, cache = load_author_works(aid, refetch)
                formal_match_safe(d, db.get_apella_field(aid))
                prev = None if rescore else db.find_result(d["key"], aid)
                if previous_result_valid(prev, works, cache["fetched_at"]):
                    prev["cache"] = cache
                    db.save_result(run_id, d["id"], d["key"], aid, prev, None)
                    continue
                prep = prepare_scoring(author, works, decomp, field_text)
                requests[f"j-{aid}"] = prep["judge"]
                for k, p in enumerate(prep["classify"]):
                    requests[f"c-{aid}-{k}"] = p
                state[aid] = {"sim_scores": prep["sim_scores"], "backend": prep["backend"], "apella": prep["apella"],
                              "digest": prep["digest"], "judge_model": prep["judge"]["model"],
                              "n_classify": len(prep["classify"]), "cache": cache}
            except Exception as e:
                _save_error(run_id, d, aid, e)
        if requests:
            batch_id = llm.batch_submit(requests)
            db.update_run(run_id, batch_json=json.dumps({"phase": "score", "batch_id": batch_id, "state": state}))
        _batch_continue(run_id)
    except Exception as e:
        traceback.print_exc()
        db.update_run(run_id, status="failed", error=str(e), finished_at=time.time())


def _wait_batch(run_id: int, batch_id: str, what: str) -> None:
    failures = 0
    while True:
        try:
            st = llm.batch_status(batch_id)
            failures = 0
        except llm.LLMError:
            failures += 1  # e.g. the network is down for a while: keep trying for about a day
            if failures > 1440:
                raise
            time.sleep(BATCH_POLL_SECONDS)
            continue
        if st["ended"]:
            return
        db.update_run(run_id, status=f"batch: {what}, {st['succeeded']} of "
                                     f"{st['succeeded'] + st['processing'] + st['errored']} answered (usually within 1 h, at most 24 h)")
        time.sleep(BATCH_POLL_SECONDS)


def _batch_continue(run_id: int) -> None:
    """Carry a batch run on from its saved phase (also after a restart of the app)."""
    try:
        run = db.get_run(run_id)
        d = get_discipline(run["discipline_id"])
        info = json.loads(run.get("batch_json") or "null")
        if info and info["phase"] == "score":
            _wait_batch(run_id, info["batch_id"], "scoring")
            decomp = llm.FieldDecomposition.model_validate(d["decomposition"])
            field_text = f"{d['title']}\n\n{d['description']}"
            schemas = {}
            for aid, st in info["state"].items():
                schemas[f"j-{aid}"] = ("judge", llm.MatchJudgment)
                for k in range(st["n_classify"]):
                    schemas[f"c-{aid}-{k}"] = ("classify", llm.InFieldClassification)
            answers = llm.batch_results(info["batch_id"], schemas)
            for aid, st in info["state"].items():
                try:
                    judgment = answers.get(f"j-{aid}", llm.LLMError("No answer in the batch"))
                    if isinstance(judgment, Exception):
                        raise judgment
                    author, _ = db.get_author(aid)
                    works = db.get_works(aid)
                    parts = []
                    for k in range(st["n_classify"]):
                        x = answers.get(f"c-{aid}-{k}", llm.LLMError("No answer in the batch"))
                        # A chunk the batch could not classify is done again directly (with the fallbacks).
                        parts += llm._classify_chunk(field_text, works[k * llm.CLASSIFY_CHUNK:(k + 1) * llm.CLASSIFY_CHUNK]) \
                            if isinstance(x, Exception) else [x]
                    prep = {**st, "judge": {"model": st["judge_model"]}}
                    result = finish_scoring(author, works, decomp, prep, judgment, llm.merge_verdicts(works, parts))
                    result.update(cache=st["cache"], scored_at=time.time(), works_fingerprint=works_fingerprint(works))
                    db.save_result(run_id, d["id"], d["key"], aid, result, None)
                except Exception as e:
                    _save_error(run_id, d, aid, e)
            run = db.get_run(run_id)
            results = {r["author_id"]: r["result"] for r in run["results"] if r["status"] == "done"}
            picks = select_for_review(d, results)
            if picks:
                reqs = {f"r-{aid}": review_params(d, aid, results[aid]) for aid in picks}
                info = {"phase": "review", "batch_id": llm.batch_submit(reqs), "picks": picks}
                db.update_run(run_id, batch_json=json.dumps(info))
            else:
                info = None
        if info and info["phase"] == "review":
            _wait_batch(run_id, info["batch_id"], f"reviewing {len(info['picks'])}")
            answers = llm.batch_results(info["batch_id"], {f"r-{a}": ("review", llm.ReviewJudgment) for a in info["picks"]})
            run = db.get_run(run_id)
            results = {r["author_id"]: r["result"] for r in run["results"] if r["status"] == "done"}
            model = settings.model_for("review")
            for aid, why in info["picks"].items():
                r, rv = results.get(aid), answers.get(f"r-{aid}")
                if r is None:
                    continue
                if isinstance(rv, llm.ReviewJudgment):
                    apply_review(r, rv, model, why)
                else:
                    r["review_error"] = str(rv or "No answer in the batch")
                db.update_result(run_id, aid, r)
        db.update_run(run_id, status="done", batch_json=None, finished_at=time.time())
    except Exception as e:
        traceback.print_exc()
        db.update_run(run_id, status="failed", error=str(e), finished_at=time.time())


def resume_batch_runs() -> None:
    """At start-up: keep waiting for batch runs that were in progress when the app stopped."""
    with db.connect() as c:
        ids = [r[0] for r in c.execute("SELECT id FROM runs WHERE batch_json IS NOT NULL AND status NOT IN ('done', 'failed')")]
    for rid in ids:
        threading.Thread(target=_batch_continue, args=(rid,), daemon=True).start()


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
    overrides = db.same_field_overrides(run["discipline_id"]) if disc else {}
    weights = discipline_weights(disc) if disc else None
    agg = discipline_subagg(disc) if disc else None
    for r in ranking:
        r["name"] = names.get(r["author_id"], r["author_id"])
        r["elector_type"] = kinds.get(r["author_id"])
        r["legal"] = legal_for(r, disc, kinds, overrides) if disc else None
        if r["status"] == "done" and disc:
            res = r["result"]
            fm = r["legal"]["formal"] if r["legal"] else formal_match(disc, db.get_apella_field(r["author_id"]), compute=False)
            shares = article_shares(res, agg)
            r["scores"] = combined_scores(fm, subarea_criterion(res, agg), shares["criterion"], weights)
            r["scores"]["subareas_mean"] = res["overall_percent"]
            r["scores"].update(unclassified_n=((r.get("result") or {}).get("legal_inputs") or {}).get("unclassified_publications") or 0)
            r["scores"].update(articles_core=shares["core"], articles_broad=shares["broad"], core_n=shares["core_n"],
                               adjacent_n=shares["adjacent_n"], papers_n=shares["papers_n"])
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
    if disc:
        missing = [r["legal"]["apella_field"] for r in ranking if r.get("legal") and r["legal"].get("formal")
                   and r["legal"]["formal"].get("parent") is None and not r["legal"]["formal"].get("identity")
                   and PARENT_MIN <= r["legal"]["formal"]["score"] < settings.formal_same_field]
        if missing:
            backfill_parent_checks(disc, missing)
    return {**{k: run[k] for k in ("id", "discipline_id", "discipline_key", "status", "error", "created_at", "finished_at")},
            "total": len(run["author_ids"]), "done": len(done), "ranking": ranking, "pending": pending,
            "baseline": baseline}


def legal_for(result: dict, d: dict, kinds: dict[str, str] | None = None, overrides: dict | None = None) -> dict | None:
    """Legal path for a scored researcher, using their current APELLA subject, their elector type in this
    discipline and the cached formal-subject match (which decides "same scientific field" when there is one)."""
    li = (result.get("result") or {}).get("legal_inputs")
    if result.get("status", "done") != "done" or not li:
        return None
    aid = result["author_id"]
    apella = db.get_apella_field(aid)
    kind = (kinds if kinds is not None else {aid: db.get_elector_type(d["id"], aid)}).get(aid)
    fm = formal_match(d, apella, compute=False)
    same_field, basis, note = same_field_for(d, aid, fm, li["same_scientific_field"], overrides)
    n, pct = legal_counts(d, li, ((result.get("result") or {}).get("method") or {}).get("papers_considered"))
    out = legal.determine(kind, apella, d["title"], n, pct, same_field,
                          identity_basis(d, apella, fm), basis, note, legal_basis(d))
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
        c.execute("UPDATE runs SET status = 'interrupted' WHERE status NOT IN ('done', 'failed', 'interrupted') "
                  "AND batch_json IS NULL")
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
    agg = discipline_subagg(d)
    experts = {e["author_id"] for e in db.list_experts(d["id"])}
    day = lambda t: dt.datetime.fromtimestamp(t).strftime("%Y-%m-%d") if t else ""
    wb = Workbook()
    ws = wb.active
    ws.title = "Ranking"
    ws.append([f"{d['title']}: ranking of {dt.datetime.fromtimestamp(rep['created_at']).strftime('%Y-%m-%d %H:%M')}"])
    ws.append([f"Combined = {round(100 * w['formal'])}% formal title + {round(100 * w['subareas'])}% subarea analysis + "
               f"{round(100 * w['articles'])}% article share (core papers + {agg['adjacent_weight']:g} × adjacent papers; missing criteria left out). Subarea analysis = "
               f"{round(100 * agg['peak_share'])}% mean of the best {agg['peak_k']} subareas + "
               f"{100 - round(100 * agg['peak_share'])}% weighted mean of all"])
    ws.append([])
    head = ["#", "Researcher", "Institution", "ORCID", "OpenAlex ID", "APELLA subject", "Internal/External", "Expert",
            "Combined", "Formal title", "Subarea analysis", "Article share", "Formal title reason",
            "Legal path", "Legal path (Greek)", "Papers in discipline", "Papers fetched", "Scored",
            "Core papers %", "Core + adjacent papers %"]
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
                   lg.get("in_field_publications"), day((res.get("cache") or {}).get("fetched_at")), day(res.get("scored_at")),
                   sc.get("articles_core"), sc.get("articles_broad")])
    for col, width in zip("ABCDEFGHIJKLMNOPQRST", (4, 28, 30, 20, 13, 34, 12, 8, 10, 10, 10, 10, 50, 40, 40, 10, 12, 12, 10, 12)):
        ws.column_dimensions[col].width = width
    ws.freeze_panes = "C5"
    buf = io.BytesIO()
    wb.save(buf)
    name = re.sub(r"[^\w\- ]+", "", d["title"])[:60].strip() or "ranking"
    return buf.getvalue(), f"{name} - ranking {run_id}.xlsx"


def busy() -> dict:
    """Work that a restart would interrupt (overnight batch rankings resume on their own and are not counted)."""
    from . import screening
    with db.connect() as c:
        runs = c.execute("SELECT COUNT(*) FROM runs WHERE status NOT IN ('done', 'failed', 'interrupted') "
                         "AND batch_json IS NULL").fetchone()[0]
        baselines = c.execute("SELECT COUNT(*) FROM runs WHERE baseline_status = 'running'").fetchone()[0]
        expert_texts = c.execute("SELECT COUNT(*) FROM discipline_experts WHERE status IN ('queued', 'running')").fetchone()[0]
        imports = c.execute("SELECT COUNT(*) FROM imports WHERE status = 'matching'").fetchone()[0] + \
            c.execute("SELECT COUNT(*) FROM import_rows WHERE status = 'adding'").fetchone()[0]
    out = {"rankings": runs, "baselines": baselines, "expert_texts": expert_texts, "imports": imports,
           "screenings": len(screening._running)}
    out["any"] = any(out.values())
    return out
