"""SQLite storage: disciplines, the researcher pool, cached papers, embeddings,
ranking runs and per-researcher assessments."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager

from .config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS authors (
    id TEXT PRIMARY KEY,
    profile_json TEXT NOT NULL,
    works_fetched_at REAL,
    in_pool INTEGER NOT NULL DEFAULT 0,
    added_at REAL
);
CREATE TABLE IF NOT EXISTS works (
    id TEXT NOT NULL,
    author_id TEXT NOT NULL,
    work_json TEXT NOT NULL,
    PRIMARY KEY (author_id, id)
);
CREATE TABLE IF NOT EXISTS embeddings (
    work_id TEXT NOT NULL,
    model TEXT NOT NULL,
    vector_json TEXT NOT NULL,
    PRIMARY KEY (work_id, model)
);
CREATE TABLE IF NOT EXISTS disciplines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    decomposition_json TEXT,
    decomposition_key TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    discipline_id INTEGER NOT NULL,
    discipline_key TEXT,
    author_ids_json TEXT NOT NULL,
    status TEXT NOT NULL,
    error TEXT,
    created_at REAL NOT NULL,
    finished_at REAL
);
CREATE TABLE IF NOT EXISTS results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER,
    discipline_id INTEGER NOT NULL,
    discipline_key TEXT NOT NULL,
    author_id TEXT NOT NULL,
    status TEXT NOT NULL,          -- done | error
    overall_percent REAL,
    result_json TEXT,
    error TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS results_lookup ON results (discipline_key, author_id, status);
CREATE INDEX IF NOT EXISTS results_run ON results (run_id);
CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at REAL NOT NULL,
    task TEXT NOT NULL,
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    batch INTEGER NOT NULL DEFAULT 0,
    tag TEXT
);
CREATE TABLE IF NOT EXISTS discipline_experts (
    discipline_id INTEGER NOT NULL,
    author_id TEXT NOT NULL,
    status TEXT NOT NULL,              -- pending | queued | running | done | error
    error TEXT,
    stats_json TEXT,
    heading_name TEXT,
    heading_institution TEXT,
    justification TEXT,
    indicative_json TEXT,
    edited INTEGER NOT NULL DEFAULT 0,  -- 1 once the user has edited the text
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (discipline_id, author_id)
);
CREATE TABLE IF NOT EXISTS discipline_members (
    discipline_id INTEGER NOT NULL,
    author_id TEXT NOT NULL,
    elector_type TEXT,                 -- internal | external, per discipline
    PRIMARY KEY (discipline_id, author_id)
);
CREATE TABLE IF NOT EXISTS discipline_subjects (
    discipline_id INTEGER NOT NULL,
    apella_norm TEXT NOT NULL,         -- normalized APELLA subject
    ai_parent INTEGER,                 -- the AI's answer: a broader subject that contains the discipline (1/0)
    ai_reason TEXT,
    decision INTEGER,                  -- the committee's ruling (1/0); NULL: not decided, the AI's answer applies
    updated_at REAL NOT NULL,
    PRIMARY KEY (discipline_id, apella_norm)
);
CREATE TABLE IF NOT EXISTS formal_matches (
    discipline_id INTEGER NOT NULL,
    text_key TEXT NOT NULL,            -- hash of the discipline text, rules and model
    apella_norm TEXT NOT NULL,         -- normalized APELLA subject
    score INTEGER NOT NULL,            -- 0-100, 100 = literal identity
    reason TEXT,
    created_at REAL NOT NULL,
    PRIMARY KEY (discipline_id, text_key, apella_norm)
);
CREATE TABLE IF NOT EXISTS imports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    filename TEXT NOT NULL,
    status TEXT NOT NULL,            -- matching | ready | failed
    error TEXT,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS import_rows (
    import_id INTEGER NOT NULL,
    row_no INTEGER NOT NULL,
    data_json TEXT NOT NULL,
    status TEXT NOT NULL,            -- pending | ready | error | adding | added | skipped
    variants_json TEXT,
    institution_en TEXT,
    candidates_json TEXT,
    chosen_author_id TEXT,
    error TEXT,
    PRIMARY KEY (import_id, row_no)
);
CREATE TABLE IF NOT EXISTS baseline_notes (
    run_id INTEGER NOT NULL,
    baseline_author_id TEXT NOT NULL,
    author_id TEXT NOT NULL,
    justification TEXT,
    error TEXT,
    created_at REAL NOT NULL,
    PRIMARY KEY (run_id, baseline_author_id, author_id)
);
"""

_init_lock = threading.Lock()
_initialized: set[str] = set()


@contextmanager
def connect():
    path = settings.db_path
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    with _init_lock:
        if path not in _initialized:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            # Databases made by the first version lack the pool columns.
            cols = {r[1] for r in conn.execute("PRAGMA table_info(authors)")}
            if "in_pool" not in cols:
                conn.execute("ALTER TABLE authors ADD COLUMN in_pool INTEGER NOT NULL DEFAULT 0")
            if "added_at" not in cols:
                conn.execute("ALTER TABLE authors ADD COLUMN added_at REAL")
            if "apella_field" not in cols:
                conn.execute("ALTER TABLE authors ADD COLUMN apella_field TEXT")
            if "metadata_json" not in cols:
                conn.execute("ALTER TABLE authors ADD COLUMN metadata_json TEXT")
            if "elector_type" not in cols:  # legacy global type; now per discipline (discipline_members)
                conn.execute("ALTER TABLE authors ADD COLUMN elector_type TEXT")
            # One-time move of the old global type to every discipline the researcher appears in
            # (a ranking or the expert list); the global column is then cleared.
            legacy = conn.execute("SELECT id, elector_type FROM authors WHERE elector_type IS NOT NULL").fetchall()
            for aid, kind in legacy:
                dids = {r[0] for r in conn.execute(
                    "SELECT DISTINCT r.discipline_id FROM results x JOIN runs r ON r.id = x.run_id WHERE x.author_id = ? "
                    "UNION SELECT discipline_id FROM discipline_experts WHERE author_id = ?", (aid, aid))}
                for did in dids:
                    conn.execute("INSERT OR IGNORE INTO discipline_members (discipline_id, author_id, elector_type) "
                                 "VALUES (?, ?, ?)", (did, aid, kind))
                conn.execute("UPDATE authors SET elector_type = NULL WHERE id = ?", (aid,))
            d_cols = {r[1] for r in conn.execute("PRAGMA table_info(disciplines)")}
            for col in ("greek_summary_json TEXT", "greek_summary_key TEXT", "weights_json TEXT", "screen_json TEXT", "subagg_json TEXT",
                        "subareas_manual_json TEXT", "identity_mode TEXT", "legal_basis TEXT"):
                if col.split()[0] not in d_cols:
                    conn.execute(f"ALTER TABLE disciplines ADD COLUMN {col}")
            f_cols = {r[1] for r in conn.execute("PRAGMA table_info(formal_matches)")}
            if "same_title" not in f_cols:  # 1: the subject is the title itself (e.g. translated); NULL: not checked
                conn.execute("ALTER TABLE formal_matches ADD COLUMN same_title INTEGER")
            if "parent" not in f_cols:  # 1: a broader subject that contains the discipline; NULL: not checked
                conn.execute("ALTER TABLE formal_matches ADD COLUMN parent INTEGER")
            if "parent_v" not in f_cols:  # version of the parent question; older "no" answers are asked again
                conn.execute("ALTER TABLE formal_matches ADD COLUMN parent_v INTEGER")
            m_cols = {r[1] for r in conn.execute("PRAGMA table_info(discipline_members)")}
            for col in ("same_field_override INTEGER", "same_field_note TEXT"):
                if col.split()[0] not in m_cols:
                    conn.execute(f"ALTER TABLE discipline_members ADD COLUMN {col}")
            e_cols = {r[1] for r in conn.execute("PRAGMA table_info(discipline_experts)")}
            if "inputs_key" not in e_cols:  # what the Greek text was written from; differs -> outdated
                conn.execute("ALTER TABLE discipline_experts ADD COLUMN inputs_key TEXT")
            i_cols = {r[1] for r in conn.execute("PRAGMA table_info(imports)")}
            for col in ("discipline_id INTEGER", "elector_type TEXT"):  # import into a discipline's shortlist
                if col.split()[0] not in i_cols:
                    conn.execute(f"ALTER TABLE imports ADD COLUMN {col}")
            run_cols = {r[1] for r in conn.execute("PRAGMA table_info(runs)")}
            for col in ("baseline_author_id TEXT", "baseline_status TEXT", "baseline_error TEXT", "batch_json TEXT",
                        "options_json TEXT"):
                if col.split()[0] not in run_cols:
                    conn.execute(f"ALTER TABLE runs ADD COLUMN {col}")
            conn.commit()
            _initialized.add(path)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


# ---------- authors and papers ----------

def save_author(profile: dict, add_to_pool: bool = False) -> None:
    with connect() as c:
        c.execute(
            "INSERT INTO authors (id, profile_json, in_pool, added_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET profile_json = excluded.profile_json"
            + (", in_pool = 1, added_at = COALESCE(authors.added_at, excluded.added_at)" if add_to_pool else ""),
            (profile["id"], json.dumps(profile), 1 if add_to_pool else 0, time.time() if add_to_pool else None),
        )


def get_author(author_id: str) -> tuple[dict | None, float | None]:
    with connect() as c:
        row = c.execute("SELECT profile_json, works_fetched_at FROM authors WHERE id = ?", (author_id,)).fetchone()
    return (json.loads(row[0]), row[1]) if row else (None, None)


def set_in_pool(author_id: str, in_pool: bool) -> None:
    with connect() as c:
        c.execute("UPDATE authors SET in_pool = ? WHERE id = ?", (1 if in_pool else 0, author_id))


def list_pool() -> list[dict]:
    with connect() as c:
        rows = c.execute(
            "SELECT a.profile_json, a.works_fetched_at, a.added_at, "
            "(SELECT COUNT(*) FROM works w WHERE w.author_id = a.id) AS n, a.apella_field, a.metadata_json "
            "FROM authors a WHERE a.in_pool = 1 ORDER BY a.added_at"
        ).fetchall()
    return [{**json.loads(r[0]), "works_fetched_at": r[1], "added_at": r[2], "cached_papers": r[3],
             "apella_field": r[4], "register": json.loads(r[5]) if r[5] else None} for r in rows]


def set_author_metadata(author_id: str, meta: dict) -> None:
    with connect() as c:
        c.execute("UPDATE authors SET metadata_json = ? WHERE id = ?", (json.dumps(meta, ensure_ascii=False), author_id))


def set_apella_field(author_id: str, text: str | None) -> None:
    with connect() as c:
        c.execute("UPDATE authors SET apella_field = ? WHERE id = ?", (text or None, author_id))


def set_elector_type(did: int, author_id: str, kind: str | None) -> None:
    """Internal or external for one discipline."""
    with connect() as c:
        c.execute("INSERT INTO discipline_members (discipline_id, author_id, elector_type) VALUES (?, ?, ?) "
                  "ON CONFLICT (discipline_id, author_id) DO UPDATE SET elector_type = excluded.elector_type",
                  (did, author_id, kind or None))


def get_elector_type(did: int, author_id: str) -> str | None:
    with connect() as c:
        row = c.execute("SELECT elector_type FROM discipline_members WHERE discipline_id = ? AND author_id = ?",
                        (did, author_id)).fetchone()
    return row[0] if row else None


def elector_types(did: int) -> dict[str, str]:
    with connect() as c:
        return {r[0]: r[1] for r in c.execute(
            "SELECT author_id, elector_type FROM discipline_members WHERE discipline_id = ? AND elector_type IS NOT NULL", (did,))}


def get_formal_match(did: int, text_key: str, apella_norm: str) -> dict | None:
    with connect() as c:
        row = c.execute("SELECT score, reason, same_title, parent, parent_v FROM formal_matches WHERE discipline_id = ? "
                        "AND text_key = ? AND apella_norm = ?", (did, text_key, apella_norm)).fetchone()
    if not row:
        return None
    b = lambda v: None if v is None else bool(v)
    parent = b(row[3])
    if parent is False and (row[4] or 1) < PARENT_VERSION:
        parent = None  # a "no" from an older version of the question: ask again
    return {"score": row[0], "reason": row[1], "same_title": b(row[2]), "parent": parent}


PARENT_VERSION = 2


def set_formal_parent(did: int, text_key: str, apella_norm: str, parent: bool, reason: str | None = None) -> None:
    with connect() as c:
        c.execute("UPDATE formal_matches SET parent = ?, parent_v = ?, reason = COALESCE(?, reason) WHERE discipline_id = ? "
                  "AND text_key = ? AND apella_norm = ?", (int(parent), PARENT_VERSION, reason, did, text_key, apella_norm))


def subject_rulings(did: int) -> dict[str, dict]:
    with connect() as c:
        b = lambda v: None if v is None else bool(v)
        return {r[0]: {"ai_parent": b(r[1]), "ai_reason": r[2], "decision": b(r[3]), "updated_at": r[4]} for r in c.execute(
            "SELECT apella_norm, ai_parent, ai_reason, decision, updated_at FROM discipline_subjects WHERE discipline_id = ?", (did,))}


def set_subject_ai(did: int, apella_norm: str, parent: bool, reason: str | None) -> None:
    with connect() as c:
        c.execute("INSERT INTO discipline_subjects (discipline_id, apella_norm, ai_parent, ai_reason, updated_at) VALUES (?, ?, ?, ?, ?) "
                  "ON CONFLICT (discipline_id, apella_norm) DO UPDATE SET ai_parent = excluded.ai_parent, "
                  "ai_reason = COALESCE(excluded.ai_reason, ai_reason), updated_at = excluded.updated_at",
                  (did, apella_norm, int(parent), reason, time.time()))


def set_subject_decision(did: int, apella_norm: str, decision: bool | None) -> None:
    with connect() as c:
        c.execute("INSERT INTO discipline_subjects (discipline_id, apella_norm, decision, updated_at) VALUES (?, ?, ?, ?) "
                  "ON CONFLICT (discipline_id, apella_norm) DO UPDATE SET decision = excluded.decision, updated_at = excluded.updated_at",
                  (did, apella_norm, None if decision is None else int(decision), time.time()))


def set_same_field_override(did: int, author_id: str, value: bool | None, note: str | None) -> None:
    with connect() as c:
        c.execute("INSERT INTO discipline_members (discipline_id, author_id, same_field_override, same_field_note) VALUES (?, ?, ?, ?) "
                  "ON CONFLICT (discipline_id, author_id) DO UPDATE SET same_field_override = excluded.same_field_override, "
                  "same_field_note = excluded.same_field_note",
                  (did, author_id, None if value is None else int(value), (note or "").strip() or None))


def same_field_overrides(did: int) -> dict[str, dict]:
    with connect() as c:
        return {r[0]: {"value": bool(r[1]), "note": r[2]} for r in c.execute(
            "SELECT author_id, same_field_override, same_field_note FROM discipline_members "
            "WHERE discipline_id = ? AND same_field_override IS NOT NULL", (did,))}


def save_formal_match(did: int, text_key: str, apella_norm: str, score: int, reason: str,
                      same_title: bool | None = None) -> None:
    with connect() as c:
        c.execute("INSERT OR REPLACE INTO formal_matches (discipline_id, text_key, apella_norm, score, reason, created_at, "
                  "same_title) VALUES (?, ?, ?, ?, ?, ?, ?)",
                  (did, text_key, apella_norm, score, reason, time.time(), None if same_title is None else int(same_title)))


def set_formal_same_title(did: int, text_key: str, apella_norm: str, same_title: bool) -> None:
    with connect() as c:
        c.execute("UPDATE formal_matches SET same_title = ? WHERE discipline_id = ? AND text_key = ? AND apella_norm = ?",
                  (int(same_title), did, text_key, apella_norm))


def set_legal_basis(did: int, basis: str | None) -> None:
    with connect() as c:
        c.execute("UPDATE disciplines SET legal_basis = ? WHERE id = ?", (basis, did))


def set_identity_mode(did: int, mode: str | None) -> None:
    with connect() as c:
        c.execute("UPDATE disciplines SET identity_mode = ? WHERE id = ?", (mode, did))


def get_apella_field(author_id: str) -> str | None:
    with connect() as c:
        row = c.execute("SELECT apella_field FROM authors WHERE id = ?", (author_id,)).fetchone()
    return row[0] if row else None


def pool_ids() -> list[str]:
    with connect() as c:
        return [r[0] for r in c.execute("SELECT id FROM authors WHERE in_pool = 1 ORDER BY added_at")]


def replace_works(author_id: str, works: list[dict]) -> None:
    with connect() as c:
        c.execute("DELETE FROM works WHERE author_id = ?", (author_id,))
        c.executemany(
            "INSERT OR REPLACE INTO works (id, author_id, work_json) VALUES (?, ?, ?)",
            [(w["id"], author_id, json.dumps(w)) for w in works],
        )
        c.execute("UPDATE authors SET works_fetched_at = ? WHERE id = ?", (time.time(), author_id))


def get_works(author_id: str) -> list[dict]:
    with connect() as c:
        rows = c.execute("SELECT work_json FROM works WHERE author_id = ?", (author_id,)).fetchall()
    works = [json.loads(r[0]) for r in rows]
    works.sort(key=lambda w: (w.get("year") or 0), reverse=True)
    return works


def get_embeddings(keys: list[str], model: str) -> dict[str, list[float]]:
    out: dict[str, list[float]] = {}
    with connect() as c:
        for i in range(0, len(keys), 500):
            chunk = keys[i : i + 500]
            q = f"SELECT work_id, vector_json FROM embeddings WHERE model = ? AND work_id IN ({','.join('?' * len(chunk))})"
            out.update({k: json.loads(v) for k, v in c.execute(q, [model, *chunk])})
    return out


def save_embeddings(vectors: dict[str, list[float]], model: str) -> None:
    with connect() as c:
        c.executemany(
            "INSERT OR REPLACE INTO embeddings (work_id, model, vector_json) VALUES (?, ?, ?)",
            [(k, model, json.dumps(v)) for k, v in vectors.items()],
        )


# ---------- disciplines ----------

def _discipline(row) -> dict:
    d = dict(row)
    d["decomposition"] = json.loads(d.pop("decomposition_json")) if d.get("decomposition_json") else None
    d["weights"] = json.loads(d.pop("weights_json")) if d.get("weights_json") else None  # None: .env defaults
    d["subagg"] = json.loads(d.pop("subagg_json")) if d.get("subagg_json") else None  # None: .env defaults
    # Subareas entered by hand (a FieldDecomposition dict); None: generated by Claude from the text.
    d["subareas_manual"] = json.loads(d.pop("subareas_manual_json")) if d.get("subareas_manual_json") else None
    return d


def set_manual_subareas(did: int, decomposition: dict | None) -> None:
    with connect() as c:
        c.execute("UPDATE disciplines SET subareas_manual_json = ? WHERE id = ?",
                  (json.dumps(decomposition) if decomposition else None, did))


def set_weights(did: int, weights: dict | None) -> None:
    with connect() as c:
        c.execute("UPDATE disciplines SET weights_json = ? WHERE id = ?", (json.dumps(weights) if weights else None, did))


def set_subagg(did: int, agg: dict | None) -> None:
    with connect() as c:
        c.execute("UPDATE disciplines SET subagg_json = ? WHERE id = ?", (json.dumps(agg) if agg else None, did))


def save_screen(did: int, screen: dict | None) -> None:
    with connect() as c:
        c.execute("UPDATE disciplines SET screen_json = ? WHERE id = ?", (json.dumps(screen) if screen else None, did))


def get_screen(did: int) -> dict | None:
    with connect() as c:
        row = c.execute("SELECT screen_json FROM disciplines WHERE id = ?", (did,)).fetchone()
    return json.loads(row[0]) if row and row[0] else None


def create_discipline(title: str, description: str) -> dict:
    now = time.time()
    with connect() as c:
        cur = c.execute(
            "INSERT INTO disciplines (title, description, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (title, description, now, now),
        )
        did = cur.lastrowid
    return get_discipline(did)


def update_discipline(did: int, title: str, description: str) -> dict | None:
    with connect() as c:
        c.execute(
            "UPDATE disciplines SET title = ?, description = ?, updated_at = ? WHERE id = ?",
            (title, description, time.time(), did),
        )
    return get_discipline(did)


def delete_discipline(did: int) -> None:
    with connect() as c:
        c.execute("DELETE FROM results WHERE discipline_id = ?", (did,))
        c.execute("DELETE FROM discipline_experts WHERE discipline_id = ?", (did,))
        c.execute("DELETE FROM discipline_members WHERE discipline_id = ?", (did,))
        c.execute("DELETE FROM formal_matches WHERE discipline_id = ?", (did,))
        c.execute("DELETE FROM discipline_subjects WHERE discipline_id = ?", (did,))
        c.execute("DELETE FROM runs WHERE discipline_id = ?", (did,))
        c.execute("DELETE FROM disciplines WHERE id = ?", (did,))


def get_discipline(did: int) -> dict | None:
    with connect() as c:
        row = c.execute("SELECT * FROM disciplines WHERE id = ?", (did,)).fetchone()
    return _discipline(row) if row else None


def list_disciplines() -> list[dict]:
    with connect() as c:
        rows = c.execute("SELECT * FROM disciplines ORDER BY updated_at DESC").fetchall()
    return [_discipline(r) for r in rows]


def save_decomposition(did: int, key: str, decomposition: dict) -> None:
    with connect() as c:
        c.execute(
            "UPDATE disciplines SET decomposition_json = ?, decomposition_key = ? WHERE id = ?",
            (json.dumps(decomposition), key, did),
        )


# ---------- runs and results ----------

def create_run(did: int, author_ids: list[str]) -> int:
    with connect() as c:
        return c.execute(
            "INSERT INTO runs (discipline_id, author_ids_json, status, created_at) VALUES (?, ?, 'queued', ?)",
            (did, json.dumps(author_ids), time.time()),
        ).lastrowid


def update_run(run_id: int, **fields) -> None:
    sets = ", ".join(f"{k} = ?" for k in fields)
    with connect() as c:
        c.execute(f"UPDATE runs SET {sets} WHERE id = ?", (*fields.values(), run_id))


def get_run(run_id: int) -> dict | None:
    with connect() as c:
        row = c.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if not row:
            return None
        res = c.execute(
            "SELECT author_id, status, overall_percent, result_json, error FROM results WHERE run_id = ?", (run_id,)
        ).fetchall()
    run = dict(row)
    run["author_ids"] = json.loads(run.pop("author_ids_json"))
    run["results"] = [
        {"author_id": r[0], "status": r[1], "overall_percent": r[2],
         "result": json.loads(r[3]) if r[3] else None, "error": r[4]}
        for r in res
    ]
    return run


def list_runs(did: int, limit: int = 10) -> list[dict]:
    with connect() as c:
        rows = c.execute(
            "SELECT r.id, r.status, r.created_at, r.finished_at, r.author_ids_json, r.discipline_key, "
            "(SELECT COUNT(*) FROM results x WHERE x.run_id = r.id) AS done "
            "FROM runs r WHERE r.discipline_id = ? ORDER BY r.id DESC LIMIT ?",
            (did, limit),
        ).fetchall()
    return [{"id": r[0], "status": r[1], "created_at": r[2], "finished_at": r[3],
             "total": len(json.loads(r[4])), "discipline_key": r[5], "done": r[6]} for r in rows]


def find_result(discipline_key: str, author_id: str) -> dict | None:
    """The latest successful assessment for this discipline version and researcher (with its row time)."""
    with connect() as c:
        row = c.execute(
            "SELECT result_json, created_at FROM results WHERE discipline_key = ? AND author_id = ? AND status = 'done' "
            "ORDER BY id DESC LIMIT 1",
            (discipline_key, author_id),
        ).fetchone()
    if not row:
        return None
    res = json.loads(row[0])
    res.setdefault("scored_at", row[1])
    return res


def save_result(run_id: int | None, did: int, key: str, author_id: str, result: dict | None, error: str | None) -> None:
    with connect() as c:
        c.execute(
            "INSERT INTO results (run_id, discipline_id, discipline_key, author_id, status, overall_percent, "
            "result_json, error, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (run_id, did, key, author_id, "error" if error else "done",
             result.get("overall_percent") if result else None,
             json.dumps(result) if result else None, error, time.time()),
        )


def update_result(run_id: int, author_id: str, result: dict) -> None:
    """Replace a run's stored result for one researcher (after a review)."""
    with connect() as c:
        c.execute("UPDATE results SET overall_percent = ?, result_json = ? WHERE run_id = ? AND author_id = ? AND status = 'done'",
                  (result.get("overall_percent"), json.dumps(result), run_id, author_id))


def delete_run(run_id: int) -> None:
    """Remove a ranking. Its successful scorings stay as stored results (detached from the ranking), so a later
    ranking can reuse them without new AI calls; its failures are dropped."""
    with connect() as c:
        c.execute("DELETE FROM results WHERE run_id = ? AND status != 'done'", (run_id,))
        c.execute("UPDATE results SET run_id = NULL WHERE run_id = ?", (run_id,))
        c.execute("DELETE FROM baseline_notes WHERE run_id = ?", (run_id,))
        c.execute("DELETE FROM runs WHERE id = ?", (run_id,))


def delete_run_results(run_id: int, author_ids: list[str]) -> None:
    """Forget a ranking's rows for these researchers (before they are scored into it again)."""
    with connect() as c:
        c.executemany("DELETE FROM results WHERE run_id = ? AND author_id = ?", [(run_id, a) for a in author_ids])


def merge_run(into: int, other: int) -> None:
    """Move the results of ranking `other` into ranking `into` (replacing its rows for those researchers),
    add its researchers to `into`, and delete `other`."""
    with connect() as c:
        ids_into = json.loads(c.execute("SELECT author_ids_json FROM runs WHERE id = ?", (into,)).fetchone()[0])
        ids_other = json.loads(c.execute("SELECT author_ids_json FROM runs WHERE id = ?", (other,)).fetchone()[0])
        moved = [r[0] for r in c.execute("SELECT DISTINCT author_id FROM results WHERE run_id = ?", (other,))]
        c.executemany("DELETE FROM results WHERE run_id = ? AND author_id = ?", [(into, a) for a in moved])
        c.execute("UPDATE results SET run_id = ? WHERE run_id = ?", (into, other))
        c.execute("DELETE FROM baseline_notes WHERE run_id = ?", (other,))
        c.execute("UPDATE runs SET author_ids_json = ? WHERE id = ?",
                  (json.dumps(ids_into + [a for a in ids_other if a not in ids_into]), into))
        c.execute("DELETE FROM runs WHERE id = ?", (other,))


# ---------- settings changed on the Settings page (override .env) ----------

def get_app_settings() -> dict:
    with connect() as c:
        return {k: json.loads(v) for k, v in c.execute("SELECT key, value_json FROM app_settings")}


def set_app_settings(values: dict) -> None:
    """values: key -> value, or None to remove the override."""
    with connect() as c:
        for k, v in values.items():
            if v is None:
                c.execute("DELETE FROM app_settings WHERE key = ?", (k,))
            else:
                c.execute("INSERT OR REPLACE INTO app_settings (key, value_json, updated_at) VALUES (?, ?, ?)",
                          (k, json.dumps(v), time.time()))


# ---------- token usage (for cost reports) ----------

def log_usage(task: str, model: str, input_tokens: int, output_tokens: int, cache_read: int = 0, batch: bool = False,
              tag: str | None = None) -> None:
    with connect() as c:
        c.execute("INSERT INTO usage (created_at, task, model, input_tokens, output_tokens, cache_read_tokens, batch, tag) "
                  "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                  (time.time(), task, model, input_tokens, output_tokens, cache_read, int(batch), tag))


def usage_rows(since: float = 0, tag: str | None = None) -> list[dict]:
    q = "SELECT task, model, input_tokens, output_tokens, cache_read_tokens, batch, tag, created_at FROM usage WHERE created_at >= ?"
    args: list = [since]
    if tag is not None:
        q += " AND tag = ?"
        args.append(tag)
    with connect() as c:
        rows = c.execute(q, args).fetchall()
    return [dict(zip(("task", "model", "input_tokens", "output_tokens", "cache_read_tokens", "batch", "tag", "created_at"), r))
            for r in rows]


# ---------- baseline justifications ----------

def get_baseline_notes(run_id: int, baseline_author_id: str) -> dict[str, dict]:
    with connect() as c:
        rows = c.execute(
            "SELECT author_id, justification, error FROM baseline_notes WHERE run_id = ? AND baseline_author_id = ?",
            (run_id, baseline_author_id),
        ).fetchall()
    return {r[0]: {"justification": r[1], "error": r[2]} for r in rows}


def save_baseline_note(run_id: int, baseline_author_id: str, author_id: str, justification: str | None, error: str | None) -> None:
    with connect() as c:
        c.execute(
            "INSERT OR REPLACE INTO baseline_notes (run_id, baseline_author_id, author_id, justification, error, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (run_id, baseline_author_id, author_id, justification, error, time.time()),
        )


# ---------- subject matter experts ----------

def save_greek_summary(did: int, key: str, summary: dict) -> None:
    with connect() as c:
        c.execute("UPDATE disciplines SET greek_summary_json = ?, greek_summary_key = ? WHERE id = ?",
                  (json.dumps(summary, ensure_ascii=False), key, did))


def get_greek_summary(did: int) -> tuple[dict | None, str | None]:
    with connect() as c:
        row = c.execute("SELECT greek_summary_json, greek_summary_key FROM disciplines WHERE id = ?", (did,)).fetchone()
    return (json.loads(row[0]) if row and row[0] else None, row[1] if row else None)


def upsert_expert(did: int, author_id: str, **fields) -> None:
    now = time.time()
    with connect() as c:
        c.execute(
            "INSERT INTO discipline_experts (discipline_id, author_id, status, created_at, updated_at) "
            "VALUES (?, ?, 'queued', ?, ?) ON CONFLICT(discipline_id, author_id) DO NOTHING",
            (did, author_id, now, now),
        )
        if fields:
            for k in ("stats_json", "indicative_json"):
                if k in fields and not isinstance(fields[k], (str, type(None))):
                    fields[k] = json.dumps(fields[k], ensure_ascii=False)
            sets = ", ".join(f"{k} = ?" for k in fields)
            c.execute(f"UPDATE discipline_experts SET {sets}, updated_at = ? WHERE discipline_id = ? AND author_id = ?",
                      (*fields.values(), now, did, author_id))


def delete_expert(did: int, author_id: str) -> None:
    with connect() as c:
        c.execute("DELETE FROM discipline_experts WHERE discipline_id = ? AND author_id = ?", (did, author_id))


def list_experts(did: int) -> list[dict]:
    with connect() as c:
        rows = c.execute(
            "SELECT e.*, a.profile_json, a.apella_field, m.elector_type FROM discipline_experts e "
            "LEFT JOIN authors a ON a.id = e.author_id "
            "LEFT JOIN discipline_members m ON m.discipline_id = e.discipline_id AND m.author_id = e.author_id "
            "WHERE e.discipline_id = ? ORDER BY e.created_at",
            (did,),
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["author"] = json.loads(d.pop("profile_json")) if d.get("profile_json") else {"id": d["author_id"]}
        d["stats"] = json.loads(d.pop("stats_json")) if d.get("stats_json") else None
        d["indicative"] = json.loads(d.pop("indicative_json")) if d.get("indicative_json") else []
        d["edited"] = bool(d["edited"])
        out.append(d)
    return out


# ---------- bulk imports ----------

def create_import(filename: str, rows: list[dict], discipline_id: int | None = None, elector_type: str | None = None) -> int:
    with connect() as c:
        iid = c.execute("INSERT INTO imports (filename, status, created_at, discipline_id, elector_type) VALUES (?, 'matching', ?, ?, ?)",
                        (filename, time.time(), discipline_id, elector_type)).lastrowid
        c.executemany("INSERT INTO import_rows (import_id, row_no, data_json, status) VALUES (?, ?, ?, 'pending')",
                      [(iid, r["row_no"], json.dumps(r, ensure_ascii=False)) for r in rows])
    return iid


def update_import(import_id: int, **fields) -> None:
    sets = ", ".join(f"{k} = ?" for k in fields)
    with connect() as c:
        c.execute(f"UPDATE imports SET {sets} WHERE id = ?", (*fields.values(), import_id))


def update_import_row(import_id: int, row_no: int, **fields) -> None:
    for k in ("variants_json", "candidates_json"):
        if k in fields and not isinstance(fields[k], (str, type(None))):
            fields[k] = json.dumps(fields[k], ensure_ascii=False)
    sets = ", ".join(f"{k} = ?" for k in fields)
    with connect() as c:
        c.execute(f"UPDATE import_rows SET {sets} WHERE import_id = ? AND row_no = ?", (*fields.values(), import_id, row_no))


def get_import(import_id: int) -> dict | None:
    with connect() as c:
        imp = c.execute("SELECT * FROM imports WHERE id = ?", (import_id,)).fetchone()
        if not imp:
            return None
        rows = c.execute("SELECT * FROM import_rows WHERE import_id = ? ORDER BY row_no", (import_id,)).fetchall()
        pool = {r[0] for r in c.execute("SELECT id FROM authors WHERE in_pool = 1")}
    out = dict(imp)
    out["rows"] = []
    for r in rows:
        d = dict(r)
        d["data"] = json.loads(d.pop("data_json"))
        d["variants"] = json.loads(d.pop("variants_json")) if d.get("variants_json") else []
        d["candidates"] = json.loads(d.pop("candidates_json")) if d.get("candidates_json") else []
        for cand in d["candidates"]:
            cand["in_pool"] = cand["id"] in pool
        out["rows"].append(d)
    return out


def list_imports(limit: int = 20) -> list[dict]:
    with connect() as c:
        rows = c.execute(
            "SELECT i.id, i.filename, i.status, i.created_at, "
            "(SELECT COUNT(*) FROM import_rows r WHERE r.import_id = i.id), "
            "(SELECT COUNT(*) FROM import_rows r WHERE r.import_id = i.id AND r.status = 'added') "
            "FROM imports i ORDER BY i.id DESC LIMIT ?", (limit,)).fetchall()
    return [{"id": r[0], "filename": r[1], "status": r[2], "created_at": r[3], "rows": r[4], "added": r[5]} for r in rows]


def delete_import(import_id: int) -> None:
    with connect() as c:
        c.execute("DELETE FROM import_rows WHERE import_id = ?", (import_id,))
        c.execute("DELETE FROM imports WHERE id = ?", (import_id,))
