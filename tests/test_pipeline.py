"""Offline tests: OpenAlex and Claude are both faked, so no network or key is needed."""
import json
import time

import anthropic
import httpx2
import pytest
from fastapi.testclient import TestClient

from app import config, db, llm, openalex, service

WORKS = [
    {"id": "W1", "doi": "https://doi.org/10.1/a", "title": "Deep reinforcement learning for robotic grasping",
     "year": 2023, "cited_by_count": 50, "type": "article", "venue": "ICRA",
     "abstract": "We train robot manipulators with deep reinforcement learning policies for grasping objects.",
     "keywords": ["reinforcement learning", "robotics"], "topics": ["Robot Manipulation"],
     "authors": ["Ada Lovelace", "Grace Hopper"]},
    {"id": "W2", "doi": None, "title": "Soil microbiome diversity in arid regions", "year": 2019,
     "cited_by_count": 10, "type": "article", "venue": "Soil Biology",
     "abstract": "Bacterial community composition of desert soils measured by amplicon sequencing.",
     "keywords": ["soil", "microbiome"], "topics": ["Soil Microbiology"], "authors": ["Ada Lovelace"]},
]

DECOMP = {"field_name": "Robot learning", "subareas": [
    {"name": "Reinforcement learning for robots", "description": "Learning control policies for robot manipulation with reinforcement learning.",
     "weight": 3, "keywords": ["reinforcement learning", "robot", "grasping"]},
    {"name": "Computer vision", "description": "Visual perception, object detection and segmentation from images.",
     "weight": 1, "keywords": ["vision", "detection", "images"]},
]}
JUDGE = {"subareas": [
    {"name": "Reinforcement learning for robots", "score": 85, "justification": "W1 is core work.", "evidence_work_ids": ["W1"]},
    {"name": "Computer vision", "score": 20, "justification": "Little direct work.", "evidence_work_ids": []},
], "overall_justification": "Good fit for robot learning; weak on vision."}


calls_by_kind = {"decompose": 0, "judge": 0}
BASELINE_TEXT = ["Strong, sustained work on robot learning that meets the level the committee requires."]


def fake_claude(requests_seen):
    def handler(request):
        body = json.loads(request.content)
        requests_seen.append(body)
        content = body["messages"][0]["content"]
        if "<papers>" in content:
            out = {"in_field_ids": ["W1", "W999"]}
        elif content.startswith("<title>"):
            out = {"summary_bullets": ["Προσανατολισμός στη ρομποτική μάθηση."], "counting_criterion": "αφορούν ρομποτική μάθηση"}
        elif content.startswith("<input>"):
            assert "Ρομποτική" in content or "apella_field" in content
            out = {"heading_name": "Lovelace Ada", "heading_institution": "Uni",
                   "justification": "Στο OpenAlex καταγράφονται 2 δημοσιεύσεις.", "indicative_work_ids": ["W1"]}
        elif "justification_input" in content:
            out = {"justification": BASELINE_TEXT[0]}
            calls_by_kind["baseline"] = calls_by_kind.get("baseline", 0) + 1
        else:
            out = DECOMP if "field_description" in content else JUDGE
            calls_by_kind["decompose" if out is DECOMP else "judge"] += 1
        return httpx2.Response(200, json={
            "id": "msg_1", "type": "message", "role": "assistant", "model": body["model"],
            "content": [{"type": "text", "text": json.dumps(out)}],
            "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 10},
        })
    return anthropic.Anthropic(api_key="test", http_client=httpx2.Client(transport=httpx2.MockTransport(handler)))


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "settings", config.Settings(db_path=str(tmp_path / "t.db")))
    for mod in (db, service, llm, openalex):
        if hasattr(mod, "settings"):
            monkeypatch.setattr(mod, "settings", config.settings)
    calls = {"works": 0}

    def fetch_works(author_id, max_works=None):
        calls["works"] += 1
        return WORKS
    monkeypatch.setattr(openalex, "fetch_works", fetch_works)
    calls_by_kind.clear(); calls_by_kind.update(decompose=0, judge=0)
    monkeypatch.setattr(openalex, "discover_authors", lambda queries, since, limit=25: [
        {"id": "A777", "name": "Found Person", "orcid": None, "works_count": 40, "cited_by_count": 9,
         "institutions": ["Lab"], "top_topics": ["Robotics"], "alternative_names": [], "discover_score": 1.0, "matching_papers": 12}])
    monkeypatch.setattr(openalex, "get_author", lambda aid: {"id": aid, "name": {"A1": "Ada Lovelace", "A2": "Ben Okafor", "A3": "Chen Wei"}.get(aid, "Xi Person"), "orcid": None,
        "works_count": 2, "cited_by_count": 60, "institutions": ["Uni"], "top_topics": ["Robotics"], "alternative_names": []})
    seen = []
    llm._client.cache_clear()
    monkeypatch.setattr(llm, "_client", lambda: fake_claude(seen))
    return calls, seen


def test_reconstruct_abstract():
    assert openalex.reconstruct_abstract({"hello": [0], "world": [1, 3], "big": [2]}) == "hello world big world"


def wait_run(c, run_id):
    for _ in range(200):
        r = c.get(f"/api/runs/{run_id}").json()
        if r["status"] in ("done", "failed", "interrupted"):
            return r
        time.sleep(0.02)
    raise AssertionError("run did not finish")


def test_discipline_pool_and_ranking(env):
    calls, seen = env
    from app.main import app
    c = TestClient(app)
    assert c.get("/").status_code == 200

    d = c.post("/api/disciplines", json={"title": "Robot learning", "description": "RL for manipulation, plus perception for robots."}).json()
    assert c.get("/api/disciplines").json()["results"][0]["title"] == "Robot learning"

    # Empty pool: nothing to rank.
    assert c.post(f"/api/disciplines/{d['id']}/runs", json={}).status_code == 404

    for aid in ("A1", "A2", "A3"):
        assert c.post("/api/pool", json={"author_id": aid}).status_code == 200
    assert len(c.get("/api/pool").json()["results"]) == 3
    assert calls["works"] == 3
    c.delete("/api/pool/A3")
    assert [a["id"] for a in c.get("/api/pool").json()["results"]] == ["A1", "A2"]

    # Rank the whole pool.
    run = wait_run(c, c.post(f"/api/disciplines/{d['id']}/runs", json={}).json()["run_id"])
    assert run["status"] == "done" and run["done"] == 2, run
    top = run["ranking"][0]["result"]
    assert top["subareas"][0]["weight"] == 0.75 and top["subareas"][0]["ai_score"] == 85
    assert top["subareas"][0]["similarity_score"] > top["subareas"][1]["similarity_score"]
    assert top["subareas"][0]["evidence"][0]["id"] == "W1"
    assert calls_by_kind == {"decompose": 1, "judge": 2}

    # Baseline: A1. A2 scores the same, so it gets a relevance justification.
    rid = run["id"]
    r = c.post(f"/api/runs/{rid}/baseline", json={"author_id": "A1"}).json()
    for _ in range(200):
        r = c.get(f"/api/runs/{rid}").json()
        if r["baseline"]["status"] != "running":
            break
        time.sleep(0.02)
    rows = {x["author_id"]: x for x in r["ranking"]}
    assert r["baseline"]["name"] == "Ada Lovelace"
    assert rows["A1"]["is_baseline"] and not rows["A1"]["above_baseline"]
    assert rows["A2"]["above_baseline"] and rows["A2"]["baseline_justification"] == BASELINE_TEXT[0]
    # A justification that names the baseline is rejected (after one retry).
    c.post(f"/api/runs/{rid}/baseline", json={"author_id": None})
    BASELINE_TEXT[0] = "Like Okafor, this person is relevant."
    c.post(f"/api/runs/{rid}/baseline", json={"author_id": "A2"})
    for _ in range(200):
        r = c.get(f"/api/runs/{rid}").json()
        if r["baseline"]["status"] != "running":
            break
        time.sleep(0.02)
    a1 = {x["author_id"]: x for x in r["ranking"]}["A1"]
    assert a1["above_baseline"] and a1.get("baseline_justification") is None and a1["baseline_error"]
    BASELINE_TEXT[0] = "Strong, sustained work on robot learning that meets the level the committee requires."
    assert c.post(f"/api/runs/{rid}/baseline", json={"author_id": "A3"}).status_code == 404
    calls_by_kind.pop("baseline")
    assert seen[0]["model"] == "claude-opus-5-5" and seen[0]["fallbacks"] == "default"
    assert seen[0]["output_config"]["effort"] == "medium"

    # Re-ranking a selected researcher reuses the cached result: no new Claude calls.
    run2 = wait_run(c, c.post(f"/api/disciplines/{d['id']}/runs", json={"author_ids": ["A1"]}).json()["run_id"])
    assert run2["done"] == 1 and calls_by_kind == {"decompose": 1, "judge": 2}

    # Editing the discipline text re-generates subareas and re-scores.
    c.put(f"/api/disciplines/{d['id']}", json={"title": "Robot learning", "description": "Edited: reinforcement learning for robots and vision."})
    assert c.get(f"/api/disciplines/{d['id']}").json()["decomposition_current"] is False
    wait_run(c, c.post(f"/api/disciplines/{d['id']}/runs", json={"author_ids": ["A1"]}).json()["run_id"])
    assert calls_by_kind == {"decompose": 2, "judge": 3}
    assert len(c.get(f"/api/disciplines/{d['id']}").json()["runs"]) == 3

    # Discover marks who is already in the pool.
    found = c.get(f"/api/disciplines/{d['id']}/discover").json()["results"]
    assert found[0]["id"] == "A777" and found[0]["in_pool"] is False

    assert c.post(f"/api/disciplines/{d['id']}/runs", json={"author_ids": ["x; drop"]}).status_code == 422
    c.delete(f"/api/disciplines/{d['id']}")
    assert c.get(f"/api/disciplines/{d['id']}").status_code == 404


def test_cut_off_claude_answer_is_clear_error(env, monkeypatch):
    def handler(request):
        return httpx2.Response(200, json={"id": "m", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": [{"type": "text", "text": '{"field_name": "x", "subar'}], "stop_reason": "max_tokens",
            "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}})
    monkeypatch.setattr(llm, "_client", lambda: anthropic.Anthropic(api_key="t", http_client=httpx2.Client(transport=httpx2.MockTransport(handler))))
    with pytest.raises(llm.LLMError):
        llm.decompose_field("Some field description that is long enough.")


def test_stale_cache_used_when_openalex_down(env, monkeypatch):
    service.load_author_works("A123")
    def down(*a, **k):
        raise openalex.OpenAlexError("down")
    monkeypatch.setattr(openalex, "get_author", down)
    _, works, info = service.load_author_works("A123", force_refresh=True)
    assert len(works) == 2 and info["source"] == "cache (refresh failed)"


def test_old_database_is_migrated(tmp_path, monkeypatch):
    import sqlite3
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE authors (id TEXT PRIMARY KEY, profile_json TEXT NOT NULL, works_fetched_at REAL)")
    con.commit(); con.close()
    monkeypatch.setattr(db, "settings", config.Settings(db_path=str(path)))
    assert db.list_pool() == []


def test_subject_matter_experts(env):
    calls, seen = env
    from app.main import app
    c = TestClient(app)
    d = c.post("/api/disciplines", json={"title": "Robot learning", "description": "RL for manipulation, plus perception for robots."}).json()
    c.post("/api/pool", json={"author_id": "A1"})
    assert c.put("/api/authors/A1/apella", json={"apella_field": "Ρομποτική"}).status_code == 200
    assert c.get("/api/pool").json()["results"][0]["apella_field"] == "Ρομποτική"
    assert c.post(f"/api/disciplines/{d['id']}/experts", json={"author_id": "A1"}).status_code == 200
    for _ in range(200):
        e = c.get(f"/api/disciplines/{d['id']}/experts").json()["results"][0]
        if e["status"] not in ("queued", "running"):
            break
        time.sleep(0.02)
    assert e["status"] == "done", e
    assert e["stats"]["in_field_publications"] == 1 and e["stats"]["in_field_percent"] == 50
    assert e["stats"]["total_publications"] == 2 and e["stats"]["since_year"] == 2019
    assert e["heading_name"] == "Lovelace Ada" and e["apella_field"] == "Ρομποτική"
    assert e["indicative"][0]["reference"].startswith("Lovelace A., Hopper G., Deep reinforcement")
    # Hand edits are kept and flagged.
    c.put(f"/api/disciplines/{d['id']}/experts/A1", json={"justification": "Νέο κείμενο."})
    e = c.get(f"/api/disciplines/{d['id']}/experts").json()["results"][0]
    assert e["justification"] == "Νέο κείμενο." and e["edited"] is True
    # Word export.
    r = c.get(f"/api/disciplines/{d['id']}/experts/export.docx")
    assert r.status_code == 200 and r.content[:2] == b"PK"
    import docx, io
    text = "\n".join(p.text for p in docx.Document(io.BytesIO(r.content)).paragraphs)
    assert "Αιτιολόγηση ένταξης" in text and "1. Lovelace Ada (Uni)" in text and "Νέο κείμενο." in text
    assert "Προσανατολισμός στη ρομποτική μάθηση." in text and "αφορούν ρομποτική μάθηση." in text
    c.delete(f"/api/disciplines/{d['id']}/experts/A1")
    assert c.get(f"/api/disciplines/{d['id']}/experts").json()["results"] == []


def test_short_author():
    from app.experts import short_author
    assert short_author("Ioannis D. Dimakopoulos") == "Dimakopoulos I.D."
    assert short_author("Plato") == "Plato"
