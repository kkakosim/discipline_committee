"""Thin client for the OpenAlex API (https://openalex.org).

OpenAlex is free and covers ORCID-linked authors, so it is the default source.
Google Scholar has no public API, so Scholar IDs cannot be looked up directly.
"""
from __future__ import annotations

import re
import time
from typing import Any

import httpx

from .config import settings

BASE = "https://api.openalex.org"
ORCID_RE = re.compile(r"(\d{4}-\d{4}-\d{4}-\d{3}[\dX])", re.I)
OPENALEX_AUTHOR_RE = re.compile(r"\b(A\d{4,})\b", re.I)

AUTHOR_FIELDS = (
    "id,display_name,orcid,works_count,cited_by_count,"
    "last_known_institutions,topics,display_name_alternatives,affiliations"
)
WORK_FIELDS = (
    "id,doi,title,publication_year,cited_by_count,type,"
    "abstract_inverted_index,keywords,topics,primary_location,authorships"
)


class OpenAlexError(RuntimeError):
    pass


def _client() -> httpx.Client:
    headers = {"User-Agent": "discipline-committee-matcher/0.1"}
    if settings.openalex_api_key:
        headers["Authorization"] = f"Bearer {settings.openalex_api_key}"
    return httpx.Client(base_url=BASE, headers=headers, timeout=30, follow_redirects=True)


def _get(client: httpx.Client, path: str, params: dict[str, Any] | None = None) -> dict:
    for attempt in range(4):
        try:
            r = client.get(path, params=params)
        except httpx.HTTPError as e:
            raise OpenAlexError(f"Could not reach OpenAlex: {e}") from e
        if r.status_code == 429:  # per-second limit; does not spend budget
            try:
                wait = float(r.headers.get("Retry-After", 1))
            except ValueError:
                wait = 1.0
            time.sleep(min(wait, 10) * (attempt + 1))
            continue
        if r.status_code == 404:
            raise OpenAlexError(f"Not found in OpenAlex: {path}")
        if r.status_code >= 400:
            raise OpenAlexError(f"OpenAlex error {r.status_code}: {r.text[:200]}")
        return r.json()
    raise OpenAlexError("OpenAlex rate limit: try again in a few seconds")


def short_id(openalex_id: str) -> str:
    return openalex_id.rstrip("/").rsplit("/", 1)[-1]


def summarize_author(a: dict) -> dict:
    insts = a.get("last_known_institutions") or []
    return {
        "id": short_id(a["id"]),
        "name": a.get("display_name"),
        "orcid": (a.get("orcid") or "").replace("https://orcid.org/", "") or None,
        "works_count": a.get("works_count", 0),
        "cited_by_count": a.get("cited_by_count", 0),
        "institutions": [i.get("display_name") for i in insts if i.get("display_name")],
        "top_topics": [t.get("display_name") for t in (a.get("topics") or [])[:5]],
        "alternative_names": (a.get("display_name_alternatives") or [])[:5],
        # Every institution OpenAlex has seen the author at, most recent first.
        "past_institutions": [((x.get("institution") or {}).get("display_name") or "")
                              for x in (a.get("affiliations") or [])][:15],
    }


def search_authors(query: str, limit: int = 10) -> list[dict]:
    """Return candidate authors for a name, ORCID iD, or OpenAlex author ID.

    Names are ambiguous, so the caller should let the user pick from the list.
    """
    query = query.strip()
    with _client() as c:
        if m := ORCID_RE.search(query):
            return [summarize_author(_get(c, f"/authors/orcid:{m.group(1).upper()}", {"select": AUTHOR_FIELDS}))]
        if m := OPENALEX_AUTHOR_RE.search(query):
            return [summarize_author(_get(c, f"/authors/{m.group(1).upper()}", {"select": AUTHOR_FIELDS}))]
        data = _get(c, "/authors", {"search": query, "per-page": limit, "select": AUTHOR_FIELDS})
    return [summarize_author(a) for a in data.get("results", [])]


def get_author(author_id: str) -> dict:
    with _client() as c:
        return summarize_author(_get(c, f"/authors/{author_id}", {"select": AUTHOR_FIELDS}))


def reconstruct_abstract(inv: dict[str, list[int]] | None) -> str:
    """OpenAlex stores abstracts as an inverted index {word: [positions]}."""
    if not inv:
        return ""
    pos = {p: w for w, ps in inv.items() for p in ps}
    return " ".join(pos[i] for i in sorted(pos))


def normalize_work(w: dict) -> dict:
    venue = ((w.get("primary_location") or {}).get("source") or {}).get("display_name")
    return {
        "id": short_id(w["id"]),
        "doi": w.get("doi"),
        "title": w.get("title") or "",
        "year": w.get("publication_year"),
        "cited_by_count": w.get("cited_by_count", 0),
        "type": w.get("type"),
        "venue": venue,
        "abstract": reconstruct_abstract(w.get("abstract_inverted_index")),
        "keywords": [k.get("display_name") for k in (w.get("keywords") or []) if k.get("display_name")],
        "topics": [t.get("display_name") for t in (w.get("topics") or []) if t.get("display_name")],
        # Author names in byline order (capped), used for publication references.
        "authors": [((a.get("author") or {}).get("display_name") or "") for a in (w.get("authorships") or [])][:40],
    }


def fetch_works(author_id: str, max_works: int | None = None) -> list[dict]:
    """All works of an author (newest first), up to max_works."""
    max_works = max_works or settings.max_works_per_author
    works: list[dict] = []
    params: dict[str, Any] = {
        "filter": f"author.id:{author_id}",
        "per-page": 200,
        "select": WORK_FIELDS,
        "sort": "publication_year:desc",
    }
    # Cursor paging needs an API key; without one use page numbers.
    use_cursor = bool(settings.openalex_api_key)
    if use_cursor:
        params["cursor"] = "*"
    else:
        params["page"] = 1
    with _client() as c:
        while len(works) < max_works:
            data = _get(c, "/works", params)
            batch = data.get("results", [])
            works.extend(normalize_work(w) for w in batch if w.get("title"))
            if not batch:
                break
            if use_cursor:
                nxt = (data.get("meta") or {}).get("next_cursor")
                if not nxt:
                    break
                params["cursor"] = nxt
            else:
                if len(batch) < params["per-page"]:
                    break
                params["page"] += 1
    return works[:max_works]


def _get_with(path: str, params: dict[str, Any]) -> dict:
    with _client() as c:
        return _get(c, path, params)


def discover_authors(queries: list[tuple[str, float]], since_year: int, limit: int = 25) -> list[dict]:
    """Suggest authors who publish on the given topics.

    queries: (search text, weight) pairs, one per subarea. For each, OpenAlex counts
    matching works since `since_year` per author (one grouped list query each); counts
    are combined by weight and the top authors are returned with their profiles.
    """
    scores: dict[str, float] = {}
    hits: dict[str, dict[str, int]] = {}
    for text, weight in queries:
        data = _get_with("/works", {
            "search": text,
            "filter": f"from_publication_date:{since_year}-01-01",
            "group_by": "authorships.author.id",
            "per-page": 200,
        })
        groups = data.get("group_by", [])
        top = max((g.get("count", 0) for g in groups), default=0) or 1
        for g in groups:
            key = g.get("key") or ""
            if not key or key == "unknown":
                continue
            aid = short_id(key)
            scores[aid] = scores.get(aid, 0.0) + weight * g["count"] / top
            hits.setdefault(aid, {})[text] = g["count"]
    best = sorted(scores, key=scores.get, reverse=True)[:limit]
    if not best:
        return []
    data = _get_with("/authors", {"filter": "openalex:" + "|".join(best), "per-page": len(best), "select": AUTHOR_FIELDS})
    profiles = {p["id"]: p for p in (summarize_author(a) for a in data.get("results", []))}
    out = []
    for aid in best:
        if aid in profiles:
            out.append({**profiles[aid], "discover_score": round(scores[aid], 3),
                        "matching_papers": sum(hits[aid].values())})
    return out


def top_works(author_id: str, n: int = 2) -> list[dict]:
    """The author's n most cited works (title, year), for telling namesakes apart."""
    data = _get_with("/works", {"filter": f"author.id:{author_id}", "sort": "cited_by_count:desc",
                                "per-page": n, "select": "id,title,publication_year,cited_by_count"})
    return [{"title": w.get("title"), "year": w.get("publication_year"), "cited_by_count": w.get("cited_by_count")}
            for w in data.get("results", []) if w.get("title")]
