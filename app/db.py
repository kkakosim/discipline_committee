"""SQLite cache for authors, their papers, embeddings and past assessments."""
from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import contextmanager

from .config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS authors (
    id TEXT PRIMARY KEY,
    profile_json TEXT NOT NULL,
    works_fetched_at REAL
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
CREATE TABLE IF NOT EXISTS assessments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    author_id TEXT NOT NULL,
    field_description TEXT NOT NULL,
    result_json TEXT NOT NULL,
    created_at REAL NOT NULL
);
"""


@contextmanager
def connect():
    path = settings.db_path
    if path != ":memory:":
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def save_author(profile: dict) -> None:
    with connect() as c:
        c.execute(
            "INSERT INTO authors (id, profile_json) VALUES (?, ?) "
            "ON CONFLICT(id) DO UPDATE SET profile_json = excluded.profile_json",
            (profile["id"], json.dumps(profile)),
        )


def get_author(author_id: str) -> tuple[dict | None, float | None]:
    with connect() as c:
        row = c.execute("SELECT profile_json, works_fetched_at FROM authors WHERE id = ?", (author_id,)).fetchone()
    return (json.loads(row[0]), row[1]) if row else (None, None)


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


def get_embeddings(work_ids: list[str], model: str) -> dict[str, list[float]]:
    out: dict[str, list[float]] = {}
    with connect() as c:
        for i in range(0, len(work_ids), 500):
            chunk = work_ids[i : i + 500]
            q = f"SELECT work_id, vector_json FROM embeddings WHERE model = ? AND work_id IN ({','.join('?' * len(chunk))})"
            out.update({wid: json.loads(v) for wid, v in c.execute(q, [model, *chunk])})
    return out


def save_embeddings(vectors: dict[str, list[float]], model: str) -> None:
    with connect() as c:
        c.executemany(
            "INSERT OR REPLACE INTO embeddings (work_id, model, vector_json) VALUES (?, ?, ?)",
            [(wid, model, json.dumps(v)) for wid, v in vectors.items()],
        )


def save_assessment(author_id: str, field_description: str, result: dict) -> int:
    with connect() as c:
        cur = c.execute(
            "INSERT INTO assessments (author_id, field_description, result_json, created_at) VALUES (?, ?, ?, ?)",
            (author_id, field_description, json.dumps(result), time.time()),
        )
        return cur.lastrowid


def list_assessments(limit: int = 20) -> list[dict]:
    with connect() as c:
        rows = c.execute(
            "SELECT id, author_id, field_description, result_json, created_at FROM assessments ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    out = []
    for id_, aid, field, res, ts in rows:
        r = json.loads(res)
        out.append({
            "id": id_, "author_id": aid, "author_name": r.get("author", {}).get("name"),
            "field_description": field[:200], "overall_percent": r.get("overall_percent"), "created_at": ts,
        })
    return out


def get_assessment(assessment_id: int) -> dict | None:
    with connect() as c:
        row = c.execute("SELECT result_json FROM assessments WHERE id = ?", (assessment_id,)).fetchone()
    return json.loads(row[0]) if row else None
