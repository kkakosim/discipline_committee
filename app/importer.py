"""Bulk import of researchers from an Excel register (e.g. the Greek register of external electors).

Each row is matched to OpenAlex candidates; nothing is added to the pool until the user picks a
candidate for a row and confirms.
"""
from __future__ import annotations

import difflib
import io
import json
import re
import threading
import time
import traceback
import unicodedata

from . import db, experts, llm, openalex, service

# Header text (normalized: no accents, upper case) -> field name. First match wins.
COLUMNS = [
    ("ΓΝΩΣΤΙΚΟ ΑΝΤΙΚΕΙΜΕΝΟ ΜΗΤΡΩΟΥ", "registry_subject"),
    ("ΓΝΩΣΤΙΚΟ ΑΝΤΙΚΕΙΜΕΝΟ ΜΕΛΟΥΣ", "member_subject"),
    ("Α/Α", "seq"),
    ("ΕΠΩΝΥΜΟ", "surname"),
    ("ΟΝΟΜΑ", "first_name"),
    ("ΤΜΗΜΑ", "department"),
    ("ΙΔΡΥΜΑ", "institution"),
    ("ΒΑΘΜΙΔΑ", "rank"),
    ("ΙΔΙΟ", "same_or_related"),
    ("ΑΙΤΙΟΛΟΓΗΣΗ", "justification"),
    ("ΦΕΚ", "fek"),
    ("ΚΩΔΙΚΟΣ ΑΠΕΛΛΑ", "apella_code"),
]
MAX_ROWS = 500
CANDIDATES_PER_ROW = 5


def norm(s) -> str:
    s = unicodedata.normalize("NFD", str(s or ""))
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return re.sub(r"\s+", " ", s).strip().upper()


def _cell(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return re.sub(r"\s+", " ", str(v)).strip()


def parse_excel(data: bytes) -> list[dict]:
    """Rows of the first sheet that has a 'Επώνυμο' header. Merged cells in the registry-subject
    column are carried down."""
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    for ws in wb.worksheets:
        rows = list(ws.iter_rows(values_only=True))
        for h, row in enumerate(rows[:40]):
            if not any(norm(c) == "ΕΠΩΝΥΜΟ" for c in row):
                continue
            colmap: dict[int, str] = {}
            for j, c in enumerate(row):
                n = norm(c)
                for key, field in COLUMNS:
                    if n.startswith(key) and field not in colmap.values():
                        colmap[j] = field
                        break
            out, last_registry = [], ""
            for r in rows[h + 1 :]:
                rec = {f: _cell(r[j]) if j < len(r) else "" for j, f in colmap.items()}
                if rec.get("registry_subject"):
                    last_registry = rec["registry_subject"]
                elif last_registry:
                    rec["registry_subject"] = last_registry
                if not rec.get("surname"):
                    continue
                rec["row_no"] = len(out) + 1
                out.append(rec)
                if len(out) >= MAX_ROWS:
                    break
            return out
    raise ValueError("No sheet with an 'Επώνυμο' (surname) column was found.")


# ELOT 743 transliteration, used when Claude is unavailable.
_DIGRAPHS = [("ΟΥ", "OU"), ("ΑΥ", "AV"), ("ΕΥ", "EV"), ("ΜΠ", "B"), ("ΝΤ", "NT"), ("ΓΚ", "GK"), ("ΓΓ", "NG")]
_LETTERS = dict(zip("ΑΒΓΔΕΖΗΘΙΚΛΜΝΞΟΠΡΣΤΥΦΧΨΩ",
                    ["A", "V", "G", "D", "E", "Z", "I", "TH", "I", "K", "L", "M", "N", "X", "O", "P", "R", "S",
                     "T", "Y", "F", "CH", "PS", "O"]))


def elot(s: str) -> str:
    s = norm(s).replace("Σ", "Σ")
    for g, l in _DIGRAPHS:
        s = s.replace(g, l)
    out = "".join(_LETTERS.get(c, c) for c in s)
    return out.title()


def is_greek(s: str) -> bool:
    return any("Ͱ" <= c <= "Ͽ" for c in s)


def _ratio(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, norm(a), norm(b)).ratio()


def clean_spellings(names: list[str]) -> list[str]:
    """Keep Latin-script spellings only, without case/accent duplicates, in the given order."""
    out, keys = [], set()
    for n in names:
        n = re.sub(r"\s+", " ", str(n or "")).strip()
        if not n or not all(c.isascii() or unicodedata.category(c) == "Mn" or "LATIN" in unicodedata.name(c, "")
                            for c in n if c.isalpha()):
            continue
        k = norm(n)
        if k not in keys:
            keys.add(k)
            out.append(n)
    # Drop genitive surnames (Karapantsiou) when the nominative (Karapantsios) is also present.
    lasts = {norm(n).split()[-1] for n in out}
    return [n for n in out if not (norm(n).split()[-1].endswith("OU") and norm(n).split()[-1][:-2] + "OS" in lasts)]


def _inst_match(target: str, insts: list[str]) -> float:
    if not target or not insts:
        return 0.0
    s = max(_ratio(target, i) for i in insts)
    t = set(norm(target).split()) - {"UNIVERSITY", "OF", "THE", "COLLEGE", "INSTITUTE"}
    if t and any(t <= set(norm(i).split()) for i in insts):
        s = 1.0
    return s


def institution_scores(cand: dict, institution_en: str, institution_raw: str) -> tuple[float, float]:
    """(match against current institutions, match against past ones), each 0..1."""
    cur = [i for i in cand.get("institutions") or [] if i]
    past = [i for i in cand.get("past_institutions") or [] if i and i not in cur]
    return (max(_inst_match(t, cur) for t in (institution_en, institution_raw)),
            max(_inst_match(t, past) for t in (institution_en, institution_raw)))


def score_candidate(cand: dict, names: list[str], institution_en: str, institution_raw: str) -> float:
    """0..1: how well an OpenAlex author fits a register row."""
    cand_names = [cand.get("name") or "", *(cand.get("alternative_names") or [])]
    name_s = 0.0
    for v in names:
        vs = norm(v).split()
        for cn in cand_names:
            cs = norm(cn).split()
            if not vs or not cs:
                continue
            surname = max(_ratio(vs[-1], c) for c in cs)          # surname anywhere in the candidate name
            # A clearly different first name (Michael for Georgios) scores 0, not a partial string match.
            first = max((r if (r := _ratio(vs[0], c)) >= 0.7 else 0.0) if len(c) > 1 else (1.0 if vs[0][0] == c[0] else 0.0) for c in cs)
            name_s = max(name_s, 0.65 * surname + 0.35 * first)
    inst_s = max(institution_scores(cand, institution_en, institution_raw))
    activity = min(1.0, (cand.get("works_count") or 0) / 30)
    return round(0.55 * name_s + 0.35 * inst_s + 0.10 * activity, 3)


def find_candidates(names: list[str], institution_en: str, institution_raw: str) -> list[dict]:
    """Search OpenAlex with up to 4 distinct spellings (word order ignored, since OpenAlex search is not
    order-sensitive), plus the surname alone when an institution is known, so that profiles under an
    unexpected first name (George for Γεώργιος) are still found and ranked by institution."""
    queries, keys = [], set()
    for n in names:
        k = frozenset(norm(n).split())
        if k and k not in keys:
            keys.add(k)
            queries.append((n, 8))
    queries = queries[:4]
    if (institution_en or institution_raw) and names and len(norm(names[0]).split()) > 1:
        queries.append((names[0].split()[-1], 25))
    seen: dict[str, dict] = {}
    for q, limit in queries:
        try:
            for c in openalex.search_authors(q, limit=limit):
                seen.setdefault(c["id"], c)
        except openalex.OpenAlexError:
            continue
    ranked = sorted(seen.values(), key=lambda c: score_candidate(c, names, institution_en, institution_raw), reverse=True)
    out = []
    for c in ranked[:CANDIDATES_PER_ROW]:
        cur, past = institution_scores(c, institution_en, institution_raw)
        c = {**c, "match_score": score_candidate(c, names, institution_en, institution_raw),
             "institution_match": "current" if cur >= 0.8 else "past" if past >= 0.8 else "none"}
        try:
            c["top_works"] = openalex.top_works(c["id"])
        except openalex.OpenAlexError:
            c["top_works"] = []
        out.append(c)
    # Auto-suggest only when the register's institution is a current affiliation (a past-only match may be
    # a namesake or an old record), the score is high, and every other candidate is either clearly behind
    # (0.1 lower) or a tiny profile (under a fifth of the works, usually a duplicate of the same person).
    def _close_rival(c, top):
        return round(top["match_score"] - c["match_score"], 3) < 0.1 and (c.get("works_count") or 0) * 5 > (top.get("works_count") or 0)
    if out and out[0]["match_score"] >= 0.75 and out[0]["institution_match"] == "current" and not any(_close_rival(c, out[0]) for c in out[1:]):
        out[0]["suggested"] = True
    # Without any institution to check, suggest only a clearly dominant profile: a good name match with
    # at least 20 works and five times the works of every other candidate (duplicates are usually tiny).
    elif out and not (institution_en or institution_raw) and out[0]["match_score"] >= 0.6:
        top, rest = out[0].get("works_count") or 0, [c.get("works_count") or 0 for c in out[1:]]
        if top >= 20 and all(top >= 5 * w for w in rest):
            out[0]["suggested"] = True
    return out


def pool_match(pool: list[dict], names: list[str], institution_en: str, institution_raw: str) -> list[dict]:
    """A researcher already in the pool who clearly fits the row (same rule as Suggested), so no OpenAlex search
    is needed. Returns [] when none fits clearly."""
    scored = sorted(((score_candidate(a, names, institution_en, institution_raw), a) for a in pool),
                    key=lambda x: -x[0])[:2]
    if not scored or scored[0][0] < 0.75:
        return []
    top_s, top = scored[0]
    cur, past = institution_scores(top, institution_en, institution_raw)
    inst = "current" if cur >= 0.8 else "past" if past >= 0.8 else "none"
    if (institution_en or institution_raw) and inst != "current":
        return []
    if len(scored) > 1 and top_s - scored[1][0] < 0.1:
        return []
    return [{**top, "match_score": top_s, "institution_match": inst, "suggested": True, "from_pool": True,
             "top_works": [{"title": w["title"], "year": w.get("year")} for w in
                           sorted(db.get_works(top["id"]), key=lambda w: -(w.get("cited_by_count") or 0))[:2]]}]


# ---------- import jobs ----------

def create_import(filename: str, data: bytes, discipline_id: int | None = None, elector_type: str | None = None) -> int:
    """discipline_id: everyone added from this import also joins that discipline's shortlist (with elector_type
    there, when given and not set yet)."""
    if discipline_id is not None:
        service.get_discipline(discipline_id)
    rows = parse_excel(data)
    if not rows:
        raise ValueError("The sheet has a header but no researcher rows.")
    import_id = db.create_import(filename, rows, discipline_id, elector_type)
    threading.Thread(target=_match_all, args=(import_id,), daemon=True).start()
    return import_id


def _match_all(import_id: int) -> None:
    try:
        rows = db.get_import(import_id)["rows"]
        brief = [{"row_no": r["row_no"], "surname": r["data"].get("surname"), "first_name": r["data"].get("first_name"),
                  "department": r["data"].get("department"), "institution": r["data"].get("institution")} for r in rows]
        try:
            spell = llm.latin_spellings(brief)
        except llm.LLMError:
            spell = {}
        pool = []
        for aid in db.pool_ids():
            a, _ = db.get_author(aid)
            if a:
                pool.append({**a, "id": aid})
        for r in rows:
            d, n = r["data"], r["row_no"]
            try:
                s = spell.get(n)
                full = f"{d.get('first_name', '')} {d.get('surname', '')}".strip()
                names = clean_spellings(list(s.latin_names) if s else [])
                fallback = f"{elot(d.get('first_name', ''))} {elot(d.get('surname', ''))}".strip() if is_greek(full) else full.title()
                if fallback not in names:
                    names.append(fallback)
                inst_en = s.institution_en if s else ""
                cands = pool_match(pool, names, inst_en, d.get("institution", "")) or \
                    find_candidates(names, inst_en, d.get("institution", ""))
                db.update_import_row(import_id, n, status="ready", variants_json=names, candidates_json=cands,
                                     institution_en=inst_en)
            except Exception as e:
                traceback.print_exc()
                db.update_import_row(import_id, n, status="error", error=str(e))
        db.update_import(import_id, status="ready")
    except Exception as e:
        traceback.print_exc()
        db.update_import(import_id, status="failed", error=str(e))


def search_person(q: str, institution: str = "") -> dict:
    """Single-researcher search with the import's matching: Greek names get Latin spelling variants
    (Claude, cheap model, plus ELOT 743), the optional institution is used for scoring, and the best
    candidate is marked Suggested under the same rule as the import. ORCID iDs and OpenAlex IDs are
    looked up directly."""
    q, institution = q.strip(), institution.strip()
    if openalex.ORCID_RE.search(q) or openalex.OPENALEX_AUTHOR_RE.search(q):
        cands = openalex.search_authors(q)
        for c in cands:
            c.update(match_score=1.0, institution_match="none", suggested=True)
            try:
                c["top_works"] = openalex.top_works(c["id"])
            except openalex.OpenAlexError:
                c["top_works"] = []
        return {"variants": [], "institution_en": "", "candidates": cands}
    names, inst_en = [], institution if not is_greek(institution) else ""
    if is_greek(q) or is_greek(institution):
        try:
            s = llm.latin_spellings([{"row_no": 1, "full_name": q, "surname": "", "first_name": "",
                                      "department": "", "institution": institution}]).get(1)
        except llm.LLMError:
            s = None
        if s:
            names = clean_spellings(list(s.latin_names))
            inst_en = s.institution_en or inst_en
    words = q.split()
    base = " ".join(elot(w) for w in words) if is_greek(q) else " ".join(w if not w.isupper() else w.title() for w in words)
    for v in (base, " ".join(base.split()[::-1])):   # the register order is often surname first
        if v and norm(v) not in {norm(n) for n in names}:
            names.append(v)
    return {"variants": names, "institution_en": inst_en, "candidates": find_candidates(names, inst_en, institution)}


def manual_search(import_id: int, row_no: int, q: str) -> list[dict]:
    imp = db.get_import(import_id)
    row = next((r for r in imp["rows"] if r["row_no"] == row_no), None) if imp else None
    if row is None:
        raise service.NotFound("Import row not found")
    names = [q] + list(row.get("variants") or [])
    seen = {c["id"]: c for c in openalex.search_authors(q, limit=10)}
    cands = sorted(seen.values(), key=lambda c: score_candidate(c, names, row.get("institution_en") or "",
                                                                 row["data"].get("institution", "")), reverse=True)
    for c in cands[:CANDIDATES_PER_ROW]:
        c["match_score"] = score_candidate(c, names, row.get("institution_en") or "", row["data"].get("institution", ""))
        try:
            c["top_works"] = openalex.top_works(c["id"])
        except openalex.OpenAlexError:
            c["top_works"] = []
    cands = cands[:CANDIDATES_PER_ROW]
    db.update_import_row(import_id, row_no, status="ready", candidates_json=cands, error=None)
    return cands


def add_chosen(import_id: int, choices: dict[int, str | None], expert_discipline_id: int | None) -> None:
    """choices: row_no -> OpenAlex author id, or None to skip the row. Runs in the background."""
    imp = db.get_import(import_id)
    if imp is None:
        raise service.NotFound("Import not found")
    if expert_discipline_id is not None:
        service.get_discipline(expert_discipline_id)
    rows = {r["row_no"]: r for r in imp["rows"]}
    for n, aid in choices.items():
        if n in rows:
            db.update_import_row(import_id, n, status="adding" if aid else "skipped", chosen_author_id=aid, error=None)
    threading.Thread(target=_add_all, args=(import_id, choices, rows, expert_discipline_id,
                                            imp.get("discipline_id"), imp.get("elector_type")), daemon=True).start()


def _add_all(import_id: int, choices: dict[int, str | None], rows: dict, expert_did: int | None,
             shortlist_did: int | None = None, kind: str | None = None) -> None:
    from . import screening
    for n, aid in choices.items():
        if not aid or n not in rows:
            continue
        d = rows[n]["data"]
        try:
            service.add_to_pool(aid)
            if d.get("member_subject"):
                db.set_apella_field(aid, d["member_subject"])
            db.set_author_metadata(aid, {k: v for k, v in d.items() if k != "row_no" and v})
            # The register lists external electors: with a chosen discipline, record them as external there.
            if expert_did is not None and not db.get_elector_type(expert_did, aid):
                db.set_elector_type(expert_did, aid, "external")
            # Register rows marked 'Ι' (same subject) can be marked as experts of a chosen discipline.
            if expert_did is not None and norm(d.get("same_or_related", "")) in ("Ι", "I"):
                experts.mark(expert_did, aid)
            if shortlist_did is not None:
                screening.change_shortlist(shortlist_did, add=[aid])
                if kind in ("internal", "external") and not db.get_elector_type(shortlist_did, aid):
                    db.set_elector_type(shortlist_did, aid, kind)
            db.update_import_row(import_id, n, status="added")
        except Exception as e:
            traceback.print_exc()
            db.update_import_row(import_id, n, status="error", error=f"Could not add: {e}")
