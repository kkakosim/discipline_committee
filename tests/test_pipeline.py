"""Offline tests: OpenAlex and Claude are both faked, so no network or key is needed."""
import json

import anthropic
import httpx2
import pytest
from fastapi.testclient import TestClient

from app import config, db, llm, openalex, service

WORKS = [
    {"id": "W1", "doi": "https://doi.org/10.1/a", "title": "Deep reinforcement learning for robotic grasping",
     "year": 2023, "cited_by_count": 50, "type": "article", "venue": "ICRA",
     "abstract": "We train robot manipulators with deep reinforcement learning policies for grasping objects.",
     "keywords": ["reinforcement learning", "robotics"], "topics": ["Robot Manipulation"]},
    {"id": "W2", "doi": None, "title": "Soil microbiome diversity in arid regions", "year": 2019,
     "cited_by_count": 10, "type": "article", "venue": "Soil Biology",
     "abstract": "Bacterial community composition of desert soils measured by amplicon sequencing.",
     "keywords": ["soil", "microbiome"], "topics": ["Soil Microbiology"]},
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


def fake_claude(requests_seen):
    def handler(request):
        body = json.loads(request.content)
        requests_seen.append(body)
        out = DECOMP if "field_description" in body["messages"][0]["content"] else JUDGE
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
    monkeypatch.setattr(openalex, "get_author", lambda aid: {"id": aid, "name": "Ada Example", "orcid": None,
        "works_count": 2, "cited_by_count": 60, "institutions": ["Uni"], "top_topics": ["Robotics"], "alternative_names": []})
    seen = []
    llm._client.cache_clear()
    monkeypatch.setattr(llm, "_client", lambda: fake_claude(seen))
    return calls, seen


def test_reconstruct_abstract():
    assert openalex.reconstruct_abstract({"hello": [0], "world": [1, 3], "big": [2]}) == "hello world big world"


def test_assess_end_to_end(env):
    calls, seen = env
    r = service.assess("A123", "Robot learning: RL for manipulation, plus perception.")
    assert [s["name"] for s in r["subareas"]] == ["Reinforcement learning for robots", "Computer vision"]
    assert r["subareas"][0]["weight"] == 0.75  # weights normalized
    assert r["subareas"][0]["ai_score"] == 85
    # Similarity must rank the robotics paper above the soil paper for the RL subarea.
    assert r["subareas"][0]["similarity_score"] > r["subareas"][1]["similarity_score"]
    assert r["subareas"][0]["evidence"][0]["id"] == "W1"
    assert 0 <= r["overall_percent"] <= 100
    # Request shape sent to Claude.
    assert seen[0]["model"] == "claude-opus-5-5"
    assert seen[0]["output_config"]["effort"] == "medium"
    assert seen[0]["output_config"]["format"]["type"] == "json_schema"
    assert seen[0]["fallbacks"] == "default"
    # Second run uses the cache instead of OpenAlex.
    r2 = service.assess("A123", "Robot learning again, with a different wording here.")
    assert calls["works"] == 1 and r2["cache"]["source"] == "cache"
    service.assess("A123", "Robot learning again, with a different wording here.", force_refresh=True)
    assert calls["works"] == 2


def test_api(env):
    from app.main import app
    c = TestClient(app)
    assert c.get("/").status_code == 200
    r = c.post("/api/assess", json={"author_id": "A123", "field_description": "Robot learning and perception for manipulation."})
    assert r.status_code == 200, r.text
    hist = c.get("/api/assessments").json()["results"]
    assert hist[0]["author_name"] == "Ada Example"
    assert c.get(f"/api/assessments/{hist[0]['id']}").json()["overall_percent"] == r.json()["overall_percent"]
    assert c.post("/api/assess", json={"author_id": "x; drop", "field_description": "short"}).status_code == 422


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
