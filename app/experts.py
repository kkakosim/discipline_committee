"""Subject matter experts of a discipline: researchers the user marks as having at least 50% of
their work in the discipline, each with a Greek justification modelled on the committee template."""
from __future__ import annotations

import datetime as dt
import io
import re
import traceback

from . import db, legal, llm, openalex, service

GREEK_MONTHS = ["Ιανουάριος", "Φεβρουάριος", "Μάρτιος", "Απρίλιος", "Μάιος", "Ιούνιος", "Ιούλιος",
                "Αύγουστος", "Σεπτέμβριος", "Οκτώβριος", "Νοέμβριος", "Δεκέμβριος"]
PAPERS_FOR_PROMPT = 40


def _field_text(d: dict) -> str:
    return f"{d['title']}\n\n{d['description']}"


def greek_summary(d: dict) -> dict:
    """Greek summary bullets and counting criterion for the discipline, regenerated after an edit."""
    cached, key = db.get_greek_summary(d["id"])
    if cached and key == d["key"]:
        return cached
    s = llm.greek_field_summary(d["title"], d["description"]).model_dump()
    db.save_greek_summary(d["id"], d["key"], s)
    return s


def short_author(name: str) -> str:
    """'Ioannis D. Dimakopoulos' -> 'Dimakopoulos I.D.' (reference style of the template)."""
    parts = [p for p in re.split(r"\s+", name.strip()) if p]
    if len(parts) < 2:
        return name.strip()
    initials = "".join(p[0] + "." for p in parts[:-1] if p[0].isalpha())
    return f"{parts[-1]} {initials}"


def reference(w: dict) -> str:
    names = [short_author(a) for a in (w.get("authors") or []) if a]
    authors = ", ".join(names[:12]) + (", et al." if len(names) > 12 else "")
    venue = w.get("venue") or ""
    tail = f"{venue} ({w.get('year')})" if venue else f"({w.get('year')})"
    return f"{authors}, {w['title']}, {tail}" if authors else f"{w['title']}, {tail}"


def compute_stats(works: list[dict], in_field: set[str], profile: dict) -> dict:
    years = [w["year"] for w in works if w.get("year")]
    inside = [w for w in works if w["id"] in in_field]
    total = len(works)
    return {
        "total_publications": total,
        "since_year": min(years) if years else None,
        "articles_and_reviews": sum(1 for w in works if w.get("type") in ("article", "review")),
        "total_citations": sum(w.get("cited_by_count") or 0 for w in works),
        "in_field_publications": len(inside),
        "in_field_percent": round(100 * len(inside) / total) if total else 0,
        "in_field_citations": sum(w.get("cited_by_count") or 0 for w in inside),
        # OpenAlex may list more works than were fetched (MAX_WORKS_PER_AUTHOR).
        "openalex_works_count": profile.get("works_count"),
        "incomplete": bool(profile.get("works_count") and profile["works_count"] > total + 5
                           and total >= service.settings.max_works_per_author),
    }


def generate(did: int, author_id: str) -> None:
    """Classify the researcher's papers, compute statistics and write the Greek text."""
    try:
        db.upsert_expert(did, author_id, status="running", error=None)
        d = service.get_discipline(did)
        summary = greek_summary(d)
        author, works, _ = service.load_author_works(author_id)
        if works and any("authors" not in w for w in works):  # cached before author lists were stored
            author, works, _ = service.load_author_works(author_id, force_refresh=True)
        if not works:
            raise service.NotFound("No papers found for this researcher in OpenAlex.")
        verdicts = llm.classify_papers(_field_text(d), works)
        in_field = llm.counted_ids(verdicts, service.legal_basis(d))
        stats = compute_stats(works, in_field, author)
        stats["core_publications"] = sum(1 for v in verdicts.values() if v == "core")
        stats["adjacent_publications"] = sum(1 for v in verdicts.values() if v == "adjacent")

        inside = sorted((w for w in works if w["id"] in in_field), key=lambda w: w.get("cited_by_count") or 0, reverse=True)
        papers = [{"id": w["id"], "title": w["title"], "venue": w.get("venue"), "year": w.get("year"),
                   "citations": w.get("cited_by_count"), "keywords": (w.get("keywords") or [])[:4]}
                  for w in inside[:PAPERS_FOR_PROMPT]]
        researcher = {"name": author.get("name"), "alternative_names": author.get("alternative_names"),
                      "institutions": author.get("institutions"), "top_topics": author.get("top_topics")}
        prompt_stats = {k: stats[k] for k in ("total_publications", "since_year", "articles_and_reviews",
                                              "total_citations", "in_field_publications", "in_field_percent",
                                              "in_field_citations")}
        apella, kind = db.get_apella_field(author_id), db.get_elector_type(did, author_id)
        fm = service.formal_match_safe(d, apella)
        # Path before the writer's same-field judgment, which counts when there is no formal-subject match.
        sf, basis, note = service.same_field_for(d, author_id, fm, True)
        pre = legal.determine(kind, apella, d["title"], stats["in_field_publications"], stats["in_field_percent"],
                              sf, service.identity_basis(d, apella, fm), basis, note)
        path = "external_candidate" if pre["path"] == "external_field" else pre["path"]
        legal_in = {"path": path, "elector_type": kind or None, "literal_identity": pre["literal_identity"],
                    "extensive_record": pre["extensive_record"], "in_field_percent": stats["in_field_percent"],
                    "formal_subject_match": fm}
        text = llm.greek_expert_justification(d["title"], summary["summary_bullets"], researcher,
                                              apella, prompt_stats, papers, legal_in)
        stats["same_scientific_field"] = sf if basis != "work" else text.same_scientific_field
        stats["apella_used"] = apella or None
        by_id = {w["id"]: w for w in inside}
        picked = [by_id[i] for i in text.indicative_work_ids if i in by_id][:5]
        for w in inside:  # top up with the most cited if Claude returned fewer than 5
            if len(picked) >= 5:
                break
            if w not in picked:
                picked.append(w)
        picked.sort(key=lambda w: w.get("year") or 0)
        db.upsert_expert(did, author_id, status="done", error=None, stats_json=stats, inputs_key=inputs_key(d, author_id),
                         heading_name=text.heading_name.strip(), heading_institution=text.heading_institution.strip(),
                         justification=text.justification.strip(),
                         indicative_json=[{"id": w["id"], "doi": w.get("doi"), "reference": reference(w)} for w in picked],
                         edited=0)
    except (openalex.OpenAlexError, llm.LLMError, service.NotFound) as e:
        db.upsert_expert(did, author_id, status="error", error=str(e))
    except Exception as e:
        traceback.print_exc()
        db.upsert_expert(did, author_id, status="error", error=f"Unexpected error: {e}")


def legal_for(e: dict, d: dict) -> dict | None:
    """Legal path of a marked expert, from the exact paper count, the current APELLA subject, the elector type
    in this discipline and the cached formal-subject match."""
    st = e.get("stats")
    if not st:
        return None
    fm = service.formal_match(d, e.get("apella_field"), compute=False)
    same, basis, note = service.same_field_for(d, e["author_id"], fm, st.get("same_scientific_field"))
    n, pct = service.legal_counts(d, st, st.get("total_publications"))
    out = legal.determine(e.get("elector_type"), e.get("apella_field"), d["title"], n, pct, same,
                          service.identity_basis(d, e.get("apella_field"), fm), basis, note, service.legal_basis(d))
    out["formal"] = fm
    out["core_publications"], out["adjacent_publications"] = st.get("core_publications"), st.get("adjacent_publications")
    out["stale"] = "apella_used" in st and (e.get("apella_field") or None) != st["apella_used"]
    return out


def inputs_key(d: dict, author_id: str) -> str:
    """What the Greek text depends on besides the papers: discipline text, APELLA subject, elector type,
    counting basis. A text written from other inputs is shown as outdated."""
    import hashlib
    raw = "\n".join([d["key"], db.get_apella_field(author_id) or "", db.get_elector_type(d["id"], author_id) or "",
                      service.legal_basis(d)])
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def mark(did: int, author_id: str) -> None:
    """Mark as expert. The Greek text is not written now: it waits for generate_pending (one button for all)."""
    service.get_discipline(did)
    author, _ = db.get_author(author_id)
    if author is None:
        service.add_to_pool(author_id)
    db.upsert_expert(did, author_id, status="pending", error=None)


def annotate(d: dict, rows: list[dict]) -> list[dict]:
    """Add `outdated` (a written text whose inputs changed since) and `needs_text`."""
    for e in rows:
        e["outdated"] = e["status"] == "done" and bool(e.get("inputs_key")) and e["inputs_key"] != inputs_key(d, e["author_id"])
        e["needs_text"] = e["status"] in ("pending", "error") or (e["outdated"] and not e["edited"])
    return rows


def generate_pending(did: int) -> int:
    """Queue every expert without a current text: new, failed, or outdated and not edited by hand."""
    d = service.get_discipline(did)
    todo = [e["author_id"] for e in annotate(d, db.list_experts(did)) if e["needs_text"]]
    for aid in todo:
        db.upsert_expert(did, aid, status="queued", error=None)
        service._executor.submit(generate, did, aid)
    return len(todo)


def regenerate(did: int, author_id: str) -> None:
    db.upsert_expert(did, author_id, status="queued", error=None)
    service._executor.submit(generate, did, author_id)


def mark_interrupted() -> None:
    with db.connect() as c:
        c.execute("UPDATE discipline_experts SET status = 'error', error = 'Interrupted by a server restart; regenerate.' "
                  "WHERE status IN ('queued', 'running')")


def _thousands(n: int) -> str:
    return f"{n:,}".replace(",", ".")


def justification_document(did: int) -> dict:
    """The experts' justification as structured content: what the Word file holds and the page shows."""
    d = service.get_discipline(did)
    experts = [e for e in db.list_experts(did) if e["status"] == "done"]
    summary = greek_summary(d)
    today = dt.date.today()
    kinds = {e.get("elector_type") for e in experts}
    who = "εξωτερικών εκλεκτόρων" if kinds == {"external"} else "εσωτερικών εκλεκτόρων" if kinds == {"internal"} else "εκλεκτόρων"
    intro = (
        f"Προτείνεται η ένταξη των παρακάτω {'εξωτερικών ' if kinds == {'external'} else 'εσωτερικών ' if kinds == {'internal'} else ''}μελών στους εκλέκτορες ίδιου γνωστικού αντικειμένου. "
        f"Τα βιβλιομετρικά στοιχεία προέρχονται από τη βάση OpenAlex ({GREEK_MONTHS[today.month - 1]} {today.year}). "
        f"Ως έργο εντός του γνωστικού αντικειμένου μετρήθηκαν οι δημοσιεύσεις που {summary['counting_criterion'].rstrip('.')}. "
        "Η καταμέτρηση στηρίχθηκε στους τίτλους και στα περιοδικά δημοσίευσης."
    )
    sections = []
    for i, e in enumerate(experts, 1):
        name = e["heading_name"] or e["author"].get("name") or e["author_id"]
        inst = e.get("heading_institution") or (e["author"].get("institutions") or [""])[0]
        sections.append({"number": i, "author_id": e["author_id"], "name": name, "institution": inst or "",
                         "heading": f"{i}. {name}" + (f" ({inst})" if inst else ""),
                         "justification": e["justification"] or "", "edited": bool(e["edited"]),
                         "indicative": [{"reference": r["reference"], "doi": r.get("doi")} for r in e["indicative"]]})
    return {"discipline_id": did, "title": f"Αιτιολόγηση ένταξης {who} ίδιου γνωστικού αντικειμένου",
            "discipline_title": d["title"], "summary_bullets": summary["summary_bullets"], "intro": intro,
            "experts": sections}


def export_docx(did: int) -> bytes:
    """Word document in the structure of the committee template (same content as justification_document)."""
    from docx import Document
    from docx.shared import Pt

    j = justification_document(did)
    doc = Document()
    style = doc.styles["Normal"]
    style.font.name = "Calibri"
    style.font.size = Pt(11)
    doc.add_heading(j["title"], level=1)
    p = doc.add_paragraph()
    p.add_run("Γνωστικό αντικείμενο: ").bold = True
    p.add_run(f"«{j['discipline_title']}».")
    doc.add_paragraph().add_run("Συνοπτική περιγραφή του γνωστικού αντικειμένου:").bold = True
    for b in j["summary_bullets"]:
        doc.add_paragraph(b, style="List Bullet")
    doc.add_paragraph(j["intro"])
    for e in j["experts"]:
        doc.add_heading(e["heading"], level=2)
        doc.add_paragraph(e["justification"])
        doc.add_paragraph().add_run("Ενδεικτικές δημοσιεύσεις:").bold = True
        for ref in e["indicative"]:
            doc.add_paragraph(ref["reference"], style="List Bullet")
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()
