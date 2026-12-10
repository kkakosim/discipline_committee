"""Which legal path, if any, makes a researcher an elector of the same subject (ίδιου γνωστικού αντικειμένου).

The criteria text lives in rules/elector_rules.md (ELECTOR_RULES_PATH). The paths it allows:
- identity:        the APELLA subject is literally the discipline's subject (internal or external);
- internal_50:     internal, not identical, but at least 50% of the work is in the subject (by exception);
- external_field:  external, not identical, but the subject belongs to the same scientific field and the
                   published record in the subject is extensive (EXTENSIVE_MIN_PAPERS in-field papers).
Anything else is 'not_met' (a related-subject elector at most). Missing inputs give 'type_missing'.
"""
from __future__ import annotations

import re
import unicodedata

from .config import settings

LABELS = {
    "identity": "Same subject: literal identity with the APELLA subject",
    "internal_50": "Internal, by exception: at least 50% of the work in the subject",
    "external_field": "External: same scientific field and extensive work in the subject",
    "not_met": "Criteria for the same subject not met",
    "type_missing": "Set internal or external to check the criteria",
}
LABELS_EL = {
    "identity": "Γραμματολογική ταύτιση γνωστικού αντικειμένου",
    "internal_50": "Εσωτερικός, κατ’ εξαίρεση: τουλάχιστον 50% του έργου στο γνωστικό αντικείμενο",
    "external_field": "Εξωτερικός: ίδιο επιστημονικό πεδίο και εκτενές έργο στο γνωστικό αντικείμενο",
    "not_met": "Δεν πληρούνται οι προϋποθέσεις ίδιου γνωστικού αντικειμένου",
    "type_missing": "Δεν έχει οριστεί αν είναι εσωτερικός ή εξωτερικός",
}


def norm_subject(s: str | None) -> str:
    """Case, accents, quotes, punctuation and spacing do not break a literal identity."""
    s = unicodedata.normalize("NFD", str(s or ""))
    s = "".join(c for c in s if unicodedata.category(c) != "Mn").lower()
    s = s.replace("&", " και ")
    s = re.sub(r"[^\w]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def subject_key(s: str | None) -> str:
    """Looser key for grouping the same subject written differently (punctuation, "και"/"and" left out)."""
    return " ".join(w for w in norm_subject(s).split() if w not in ("και", "and", "kai"))


def literal_identity(apella: str | None, discipline_title: str) -> bool:
    a = norm_subject(apella)
    return bool(a) and a == norm_subject(discipline_title)


IDENTITY_BASIS = {"literal": "the same wording", "translation": "the same title in another language",
                  "near": "near-identical wording"}


def determine(elector_type: str | None, apella: str | None, discipline_title: str,
              in_field_publications: int | None, in_field_percent: float | None,
              same_scientific_field: bool | None, identity_basis: str | None = None,
              same_field_basis: str | None = None, same_field_note: str | None = None,
              share_basis: str | None = None) -> dict:
    """The legal path, with the facts behind it. Counts come from the paper classification.
    identity_basis: why the subject counts as identical under the discipline's identity rule ("literal",
    "translation" or "near"), or None; when not given, only literal identity counts."""
    if identity_basis is None and literal_identity(apella, discipline_title):
        identity_basis = "literal"
    identity = identity_basis is not None
    extensive = in_field_publications is not None and in_field_publications >= settings.extensive_min_papers
    if identity:
        path = "identity"
    elif elector_type == "internal":
        path = "internal_50" if (in_field_percent or 0) >= 50 else "not_met"
    elif elector_type == "external":
        path = "external_field" if (same_scientific_field and extensive) else "not_met"
    else:
        path = "type_missing"
    pct = round(in_field_percent or 0)
    n = in_field_publications or 0
    if path == "identity":
        reason = f"The APELLA subject is the discipline's title ({IDENTITY_BASIS.get(identity_basis, 'the same wording')})."
        short = None
    elif path == "internal_50":
        reason = f"Internal: the APELLA subject is not identical, but {pct}% of the work is in the subject (50% needed)."
        short = None
    elif path == "external_field":
        how = {"parent": "the APELLA subject is a broader subject that contains the discipline (AI suggestion, not yet confirmed by the committee), so it is in the same scientific field",
               "parent_confirmed": "the committee confirmed the APELLA subject as a broader subject that contains the discipline, so it is in the same scientific field",
               "manual": "the committee set it to the same scientific field" + (f" ({same_field_note})" if same_field_note else ""),
               "work": "the work was judged to be in the same scientific field"}.get(same_field_basis, "it is in the same scientific field")
        reason = (f"External: the APELLA subject is not identical, but {how}, and "
                  f"{n} papers are in the subject (at least {settings.extensive_min_papers} needed).")
        short = None
    elif path == "not_met" and elector_type == "internal":
        reason = (f"Internal: the APELLA subject {'is not entered' if not apella else 'does not count as identical to the discipline title'}, "
                  f"and only {pct}% of the work is in the subject, below the 50% needed by exception.")
        short = f"not met: internal, {pct}% < 50%"
    elif path == "not_met":
        fails = []
        if not same_scientific_field:
            fails.append(("the committee set it to not the same scientific field" + (f" ({same_field_note})" if same_field_note else ""))
                         if same_field_basis == "manual" else
                         "the committee ruled that the APELLA subject does not contain the discipline"
                         if same_field_basis == "parent_rejected" else
                         "the subject was not judged to be in the same scientific field" if same_scientific_field is False
                         else "the same-field question was not judged")
        if not extensive:
            fails.append(f"only {n} papers are in the subject (at least {settings.extensive_min_papers} needed)")
        reason = (f"External: the APELLA subject {'is not entered' if not apella else 'does not count as identical to the discipline title'}, "
                  f"and " + " and ".join(fails) + ".")
        short = "not met: " + ("not same field" if not same_scientific_field else f"{n} < {settings.extensive_min_papers} papers")
    else:
        reason = "Set Internal or External for this discipline: the criteria differ."
        short = None
    return {
        "path": path, "label": LABELS[path], "label_el": LABELS_EL[path], "reason": reason, "short": short,
        "qualifies": path in ("identity", "internal_50", "external_field"),
        "elector_type": elector_type or None, "apella_field": apella or None, "literal_identity": identity, "identity_basis": identity_basis,
        "in_field_publications": in_field_publications, "in_field_percent": in_field_percent,
        "share_basis": share_basis or settings.legal_share_basis,
        "extensive_record": extensive, "extensive_min_papers": settings.extensive_min_papers,
        "same_scientific_field": same_scientific_field, "same_field_basis": same_field_basis, "same_field_note": same_field_note,
    }
