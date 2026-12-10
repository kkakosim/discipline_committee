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
], "overall_justification": "Good fit for robot learning; weak on vision.",
   "same_scientific_field": True, "same_field_reason": "Machine learning for robots is part of robotics."}


calls_by_kind = {"decompose": 0, "judge": 0}
FORMAL = [{"relation": "same_field", "core_coverage": 42}]
TITLE_SAME = [False]
PARENT = [False]
REVIEW_SCORE = [None]  # None: the review confirms the judge's scores
BASELINE_TEXT = ["Strong, sustained work on robot learning that meets the level the committee requires."]


def fake_claude(requests_seen):
    def handler(request):
        body = json.loads(request.content)
        requests_seen.append(body)
        content = body["messages"][0]["content"]
        if content.startswith("<rows>"):
            rows = json.loads(content.split("<rows>\n", 1)[1].rsplit("\n</rows>", 1)[0])
            out = {"rows": [{"row_no": r["row_no"], "latin_names": ["Spyros Pandis", "Spyridon Pandis", "Spyros Pandisи"] if r["surname"] == "ΠΑΝΔΗΣ" or "Πανδής" in r.get("full_name", "") else [f"{r['first_name'].title()} {r['surname'].title()}"],
                             "institution_en": "University of Patras" if r["institution"] == "ΠΑΝΕΠΙΣΤΗΜΙΟ ΠΑΤΡΩΝ" else r["institution"],
                             "department_en": ""} for r in rows]}
        elif "<parent_candidate>" in content:
            out = {"contains_discipline": PARENT[0], "reason": "Checked parent."}
            calls_by_kind["parent"] = calls_by_kind.get("parent", 0) + 1
        elif "<this_subarea>" in content:
            out = {"name": "Grasping", "description": "Robotic grasping and in-hand manipulation.", "keywords": ["grasp", "gripper", "dexterous manipulation"]}
        elif content.startswith("<discipline_title>") and "<formal_subject>" not in content and "<subareas>" in content:
            out = {"overlaps": [{"first": "Grasping", "second": "Manipulation", "reason": "Same papers."},
                                {"first": "Grasping", "second": "Nonexistent", "reason": "x"}],
                   "missing": [{"topic": "Perception", "reason": "The description names perception."}], "note": "One overlap, one gap."}
        elif content.startswith("<discipline_title>") and "<discipline_description>" not in content:
            out = {"same_title": TITLE_SAME[0], "reason": "Checked."}
            calls_by_kind["title"] = calls_by_kind.get("title", 0) + 1
        elif content.startswith("<discipline_title>"):
            out = {**FORMAL[0], "reason": "Machine learning overlaps robot learning."}
        elif "<profiles>" in content:
            profs = json.loads(content.split("<profiles>\n", 1)[1].rsplit("\n</profiles>", 1)[0])
            out = {"researchers": [{"id": p["id"], "relevance": 70, "reason": "Robotics topics."} for p in profs]}
        elif "<papers>" in content:
            out = {"papers": [{"id": "W1", "verdict": "core"}, {"id": "W2", "verdict": "adjacent"}, {"id": "W999", "verdict": "core"}]}
        elif content.startswith("<title>"):
            out = {"summary_bullets": ["Προσανατολισμός στη ρομποτική μάθηση."], "counting_criterion": "αφορούν ρομποτική μάθηση"}
        elif content.startswith("<input>"):
            assert "Ρομποτική" in content or "apella_field" in content
            out = {"same_scientific_field": True, "heading_name": "Lovelace Ada", "heading_institution": "Uni",
                   "justification": "Στο OpenAlex καταγράφονται 2 δημοσιεύσεις.", "indicative_work_ids": ["W1"]}
        elif content.startswith("<review_input>"):
            changed = [] if REVIEW_SCORE[0] is None else [{**JUDGE["subareas"][0], "score": REVIEW_SCORE[0], "justification": "Only W1."}]
            out = {"changed_subareas": changed, "overall_justification": "", "same_scientific_field": True, "same_field_reason": "",
                   "review_note": "Confirmed the first assessment." if REVIEW_SCORE[0] is None else "Lowered RL: one paper."}
            calls_by_kind["review"] = calls_by_kind.get("review", 0) + 1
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
    monkeypatch.setattr(config, "BASE_SETTINGS", config.settings)
    for mod in (db, service, llm, openalex):
        if hasattr(mod, "settings"):
            monkeypatch.setattr(mod, "settings", config.settings)
    calls = {"works": 0}

    def fetch_works(author_id, max_works=None):
        calls["works"] += 1
        return WORKS
    monkeypatch.setattr(openalex, "fetch_works", fetch_works)
    calls_by_kind.clear(); calls_by_kind.update(decompose=0, judge=0)
    REVIEW_SCORE[0] = None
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
    for _ in range(1500):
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
    assert {k: v for k, v in calls_by_kind.items() if k != "review"} == {"decompose": 1, "judge": 2}

    # Legal path: needs the elector type, which is set per discipline.
    did = d["id"]
    leg = {x["author_id"]: x["legal"] for x in run["ranking"]}
    assert leg["A1"]["path"] == "type_missing"
    assert c.put(f"/api/disciplines/{did}/authors/A1/elector_type", json={"elector_type": "bogus"}).status_code == 422
    c.put(f"/api/disciplines/{did}/authors/A1/elector_type", json={"elector_type": "external"})
    c.put("/api/authors/A2/apella", json={"apella_field": "ROBOT  Learning"})   # literal identity: no Claude call
    c.put(f"/api/disciplines/{did}/authors/A2/elector_type", json={"elector_type": "internal"})
    rep = c.get(f"/api/runs/{run['id']}").json()["ranking"]
    rows = {x["author_id"]: x for x in rep}
    assert rows["A1"]["legal"]["path"] in ("external_field", "not_met") and rows["A1"]["elector_type"] == "external"
    assert rows["A2"]["legal"]["path"] == "identity" and rows["A2"]["legal"]["literal_identity"]
    # Three criteria and the combined score: A2's formal match (100) lifts it to the top.
    s2 = rows["A2"]["scores"]
    assert s2["formal"] == 100 and s2["subareas"] >= rows["A2"]["result"]["overall_percent"] and s2["articles"] is not None
    assert rows["A1"]["scores"]["formal"] is None and rows["A1"]["scores"]["formal_missing"]
    assert rep[0]["author_id"] == "A2" and s2["combined"] == round((100 * 0.5 + s2["subareas"] * 0.3 + s2["articles"] * 0.2), 1)
    # The balance is per discipline: all weight on the subarea analysis ranks by that alone.
    assert c.put(f"/api/disciplines/{did}/weights", json={"formal": 0, "subareas": 2, "articles": 0}).status_code == 422
    w = c.put(f"/api/disciplines/{did}/weights", json={"formal": 0, "subareas": 1, "articles": 0}).json()["weights"]
    assert w == {"formal": 0.0, "subareas": 1.0, "articles": 0.0}
    r_sub = {x["author_id"]: x["scores"] for x in c.get(f"/api/runs/{run['id']}").json()["ranking"]}
    assert r_sub["A2"]["combined"] == r_sub["A2"]["subareas"]
    assert c.get(f"/api/disciplines/{did}").json()["weights_effective"]["subareas"] == 1.0
    assert c.put(f"/api/disciplines/{did}/weights").json()["default"] is True
    assert c.get(f"/api/disciplines/{did}").json()["weights_effective"] == {"formal": 0.5, "subareas": 0.3, "articles": 0.2}
    # A non-identical APELLA subject is scored by Claude in the background and cached.
    c.put("/api/authors/A1/apella", json={"apella_field": "Μηχανική Μάθηση"})
    for _ in range(100):
        a1 = {x["author_id"]: x for x in c.get(f"/api/runs/{run['id']}").json()["ranking"]}["A1"]
        if a1["scores"]["formal"] is not None:
            break
        time.sleep(0.02)
    assert a1["scores"]["formal"] == 70 and a1["legal"]["same_scientific_field"] is True   # 60 + 24 * 0.42
    formal_call = next(b for b in seen if b["messages"][0]["content"].startswith("<discipline_title>"))
    assert formal_call["model"] == "claude-sonnet-5-5"
    # Another discipline has its own (empty) types.
    d2 = c.post("/api/disciplines", json={"title": "Other field", "description": "Something else entirely, for the test."}).json()
    assert c.get(f"/api/disciplines/{d2['id']}/experts").status_code == 200
    assert db.elector_types(d2["id"]) == {} and db.elector_types(did) == {"A1": "external", "A2": "internal"}
    c.put("/api/authors/A1/apella", json={"apella_field": ""})

    # Baseline: A1. A2 scores the same, so it gets a relevance justification.
    rid = run["id"]
    r = c.post(f"/api/runs/{rid}/baseline", json={"author_id": "A1"}).json()
    for _ in range(1500):
        r = c.get(f"/api/runs/{rid}").json()
        if r["baseline"]["status"] != "running":
            break
        time.sleep(0.02)
    rows = {x["author_id"]: x for x in r["ranking"]}
    assert r["baseline"]["name"] == "Ada Lovelace"
    assert rows["A1"]["is_baseline"] and not rows["A1"]["above_baseline"]
    assert rows["A2"]["above_baseline"] and rows["A2"]["baseline_justification"] == BASELINE_TEXT[0]
    assert next(b for b in seen if "justification_input" in b["messages"][0]["content"])["model"] == "claude-sonnet-5-5"
    # A justification that names the baseline is rejected (after one retry).
    c.post(f"/api/runs/{rid}/baseline", json={"author_id": None})
    BASELINE_TEXT[0] = "Like Okafor, this person is relevant."
    c.post(f"/api/runs/{rid}/baseline", json={"author_id": "A2"})
    for _ in range(1500):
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
    assert run2["done"] == 1 and {k: v for k, v in calls_by_kind.items() if k != "review"} == {"decompose": 1, "judge": 2}

    # Editing the discipline text re-generates subareas and re-scores.
    c.put(f"/api/disciplines/{d['id']}", json={"title": "Robot learning", "description": "Edited: reinforcement learning for robots and vision."})
    assert c.get(f"/api/disciplines/{d['id']}").json()["decomposition_current"] is False
    wait_run(c, c.post(f"/api/disciplines/{d['id']}/runs", json={"author_ids": ["A1"]}).json()["run_id"])
    assert {k: v for k, v in calls_by_kind.items() if k != "review"} == {"decompose": 2, "judge": 3}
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
    e = c.get(f"/api/disciplines/{d['id']}/experts").json()["results"][0]
    assert e["status"] == "pending" and e["needs_text"]
    assert c.post(f"/api/disciplines/{d['id']}/experts/generate").json()["queued"] == 1
    for _ in range(1500):
        e = c.get(f"/api/disciplines/{d['id']}/experts").json()["results"][0]
        if e["status"] not in ("queued", "running"):
            break
        time.sleep(0.02)
    assert e["status"] == "done", e
    # Default LEGAL_SHARE_BASIS=broad: the core paper (W1) and the adjacent one (W2) both count.
    assert e["stats"]["core_publications"] == 1 and e["stats"]["adjacent_publications"] == 1
    assert e["stats"]["in_field_publications"] == 2 and e["stats"]["in_field_percent"] == 100
    assert e["stats"]["total_publications"] == 2 and e["stats"]["since_year"] == 2019
    assert e["heading_name"] == "Lovelace Ada" and e["apella_field"] == "Ρομποτική"
    assert any(r["reference"].startswith("Lovelace A., Hopper G., Deep reinforcement") for r in e["indicative"])
    # A changed APELLA subject makes the text outdated; Generate texts then rewrites it (not if edited by hand).
    assert not e["outdated"]
    c.put("/api/authors/A1/apella", json={"apella_field": "Ρομποτική Μάθηση"})
    e = c.get(f"/api/disciplines/{d['id']}/experts").json()["results"][0]
    assert e["outdated"] and e["needs_text"]
    c.put("/api/authors/A1/apella", json={"apella_field": "Ρομποτική"})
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
    assert 'filename="experts-justification-' in r.headers["content-disposition"]
    # The same document for review on the page.
    j = c.get(f"/api/disciplines/{d['id']}/experts/document").json()
    assert j["title"].startswith("Αιτιολόγηση ένταξης") and j["discipline_title"] == d["title"]
    assert j["summary_bullets"] == ["Προσανατολισμός στη ρομποτική μάθηση."] or "Προσανατολισμός στη ρομποτική μάθηση." in j["summary_bullets"]
    e0 = j["experts"][0]
    assert e0["heading"] == "1. Lovelace Ada (Uni)" and e0["justification"] == "Νέο κείμενο." and e0["edited"] is True
    assert "αφορούν ρομποτική μάθηση." in j["intro"]
    c.delete(f"/api/disciplines/{d['id']}/experts/A1")
    assert c.get(f"/api/disciplines/{d['id']}/experts").json()["results"] == []


def test_short_author():
    from app.experts import short_author
    assert short_author("Ioannis D. Dimakopoulos") == "Dimakopoulos I.D."
    assert short_author("Plato") == "Plato"


def make_register_xlsx() -> bytes:
    import io
    from openpyxl import Workbook
    wb = Workbook(); ws = wb.active
    ws.append([None, "ΠΟΛΥΤΕΧΝΙΚΗ ΣΧΟΛΗ"])
    ws.append([None, "ΤΜΗΜΑ Χημικών Μηχανικών"])
    ws.append([None, "Γνωστικό Αντικείμενο Μητρώου", "α/α", "Επώνυμο", "Όνομα", "Τμήμα", "Ίδρυμα", "Βαθμίδα",
               "Γνωστικό Αντικείμενο\nμέλους ΔΕΠ", "ΙΔΙΟ (Ι) ή ΣΥΝΑΦΕΣ (Σ) με αυτό του", "ΑΙΤΙΟΛΟΓΗΣΗ", "ΦΕΚ διορισμού", "Κωδικός ΑΠΕΛΛΑ"])
    ws.append([None, "Φαινόμενα Μεταφοράς", 1, "ΠΑΝΔΗΣ", "ΣΠΥΡΙΔΩΝ", "ΧΗΜΙΚΩΝ ΜΗΧΑΝΙΚΩΝ", "ΠΑΝΕΠΙΣΤΗΜΙΟ ΠΑΤΡΩΝ", "ΚΑΘΗΓΗΤΗΣ",
               "ΠΕΡΙΒΑΛΛΟΝΤΙΚΕΣ ΔΙΕΡΓΑΣΙΕΣ", "Ι", "Τουλάχιστον 50% του συνολικού έργου στο γνωστικο αντικείμενο", "86/21-4-2003", 3924])
    ws.append([None, None, 2, "Angeli", "Panagiota", "Chemical Engineering", "University College London", "ΚΑΘΗΓΗΤΡΙΑ",
               "CHEMICAL ENGINEERING", "Σ", "Συναφές", None, 2])
    ws.append([None, None, None, None, None])
    buf = io.BytesIO(); wb.save(buf); return buf.getvalue()


def test_parse_register_and_transliterate():
    from app import importer
    rows = importer.parse_excel(make_register_xlsx())
    assert len(rows) == 2
    assert rows[0]["surname"] == "ΠΑΝΔΗΣ" and rows[0]["member_subject"] == "ΠΕΡΙΒΑΛΛΟΝΤΙΚΕΣ ΔΙΕΡΓΑΣΙΕΣ"
    assert rows[0]["apella_code"] == "3924" and rows[0]["same_or_related"] == "Ι"
    assert rows[1]["registry_subject"] == "Φαινόμενα Μεταφοράς"  # merged cell carried down
    assert importer.elot("ΠΑΝΔΗΣ") == "Pandis" and importer.elot("ΣΠΥΡΙΔΩΝ") == "Spyridon"


def test_bulk_import_flow(env, monkeypatch):
    calls, seen = env
    from app.main import app
    c = TestClient(app)
    people = {
        "A10": {"id": "A10", "name": "Spyros N. Pandis", "orcid": None, "works_count": 400, "cited_by_count": 50000,
                "institutions": ["University of Patras"], "past_institutions": ["Carnegie Mellon University"],
                "top_topics": ["Aerosols"], "alternative_names": ["S. N. Pandis"]},
        "A11": {"id": "A11", "name": "Spyros Pandis", "orcid": None, "works_count": 3, "cited_by_count": 4,
                "institutions": ["Some Hospital"], "past_institutions": [], "top_topics": ["Medicine"], "alternative_names": []},
        "A20": {"id": "A20", "name": "Panagiota Angeli", "orcid": None, "works_count": 200, "cited_by_count": 7000,
                "institutions": ["University College London"], "past_institutions": [], "top_topics": ["Multiphase flow"], "alternative_names": []},
    }
    def search(q, limit=10):
        ql = q.lower()
        return [p for p in people.values() if ql.split()[-1] in p["name"].lower()]
    monkeypatch.setattr(openalex, "search_authors", search)
    monkeypatch.setattr(openalex, "top_works", lambda aid, n=2: [{"title": "Top paper", "year": 2020, "cited_by_count": 9}])
    monkeypatch.setattr(openalex, "get_author", lambda aid: people.get(aid, {**people["A20"], "id": aid}))

    d = c.post("/api/disciplines", json={"title": "Φαινόμενα Μεταφοράς", "description": "Transport phenomena and complex fluid flows."}).json()
    r = c.post("/api/imports?filename=reg.xlsx", content=make_register_xlsx())
    assert r.status_code == 200, r.text
    iid = r.json()["import_id"]
    for _ in range(1500):
        imp = c.get(f"/api/imports/{iid}").json()
        if imp["status"] != "matching":
            break
        time.sleep(0.02)
    assert imp["status"] == "ready"
    row1, row2 = imp["rows"]
    assert row1["candidates"][0]["id"] == "A10" and row1["candidates"][0].get("suggested")
    assert "Spyros Pandis" in row1["variants"]
    assert row2["candidates"][0]["id"] == "A20"
    # Manual search replaces the candidates of a row.
    cands = c.post(f"/api/imports/{iid}/rows/2/search", json={"q": "Panagiota Angeli"}).json()["candidates"]
    assert cands[0]["id"] == "A20"
    # Add row 1, skip row 2; mark 'Ι' rows as experts of the discipline.
    assert c.post(f"/api/imports/{iid}/add", json={"choices": {"1": "A10", "2": None}, "expert_discipline_id": d["id"]}).status_code == 200
    for _ in range(1500):
        imp = c.get(f"/api/imports/{iid}").json()
        if all(x["status"] in ("added", "skipped", "error") for x in imp["rows"]):
            break
        time.sleep(0.02)
    assert [x["status"] for x in imp["rows"]] == ["added", "skipped"], imp["rows"]
    pool = {a["id"]: a for a in c.get("/api/pool").json()["results"]}
    assert set(pool) == {"A10"}
    assert pool["A10"]["apella_field"] == "ΠΕΡΙΒΑΛΛΟΝΤΙΚΕΣ ΔΙΕΡΓΑΣΙΕΣ" and pool["A10"]["register"]["apella_code"] == "3924"
    for _ in range(1500):
        ex = c.get(f"/api/disciplines/{d['id']}/experts").json()["results"]
        if ex and ex[0]["status"] not in ("queued", "running"):
            break
        time.sleep(0.02)
    assert [e["author_id"] for e in ex] == ["A10"] and ex[0]["status"] == "pending" and ex[0]["needs_text"]
    assert not any(b["messages"][0]["content"].startswith("<input>") for b in seen)   # no text until asked
    assert c.post(f"/api/disciplines/{d['id']}/experts/generate").json()["queued"] == 1
    for _ in range(1500):
        ex = c.get(f"/api/disciplines/{d['id']}/experts").json()["results"]
        if ex[0]["status"] not in ("queued", "running"):
            break
        time.sleep(0.02)
    assert ex[0]["status"] == "done" and not ex[0]["needs_text"]
    assert db.elector_types(d["id"]) == {"A10": "external"}
    spell = next(b for b in seen if b["messages"][0]["content"].startswith("<rows>"))
    assert spell["model"] == "claude-haiku-5-5" and "fallbacks" not in spell
    classify = next(b for b in seen if "<papers>" in b["messages"][0]["content"])
    assert classify["model"] == "claude-haiku-5-5"
    expert = next(b for b in seen if b["messages"][0]["content"].startswith("<input>"))
    assert expert["model"] == "claude-opus-5-5" and expert["fallbacks"] == "default"
    assert c.post(f"/api/imports/{iid}/add", json={"choices": {"1": "bad"}}).status_code == 422
    assert c.post("/api/imports", content=b"not a workbook").status_code == 400

    # Import straight into a discipline: A10 (already in the pool) is matched without an OpenAlex search,
    # added researchers join the shortlist, marked Internal there.
    d2 = c.post("/api/disciplines", json={"title": "Αεροζόλ", "description": "Atmospheric aerosols and their formation processes."}).json()
    searched = []
    monkeypatch.setattr(openalex, "search_authors", lambda q, limit=10: searched.append(q) or search(q, limit))
    assert c.post(f"/api/imports?filename=reg.xlsx&discipline_id=999", content=make_register_xlsx()).status_code == 404
    iid2 = c.post(f"/api/imports?filename=reg.xlsx&discipline_id={d2['id']}&elector_type=internal", content=make_register_xlsx()).json()["import_id"]
    for _ in range(1500):
        imp = c.get(f"/api/imports/{iid2}").json()
        if imp["status"] != "matching":
            break
        time.sleep(0.02)
    r1, r2 = imp["rows"]
    assert imp["discipline_id"] == d2["id"] and r1["candidates"][0]["id"] == "A10" and r1["candidates"][0]["from_pool"]
    assert not any("pandis" in q.lower() for q in searched) and any("angeli" in q.lower() for q in searched)
    c.post(f"/api/imports/{iid2}/add", json={"choices": {"1": "A10", "2": "A20"}})
    for _ in range(1500):
        imp = c.get(f"/api/imports/{iid2}").json()
        if all(x["status"] in ("added", "skipped", "error") for x in imp["rows"]):
            break
        time.sleep(0.02)
    sc = c.get(f"/api/disciplines/{d2['id']}/screen").json()
    assert sorted(sc["shortlist"]["author_ids"]) == ["A10", "A20"]
    assert db.elector_types(d2["id"]) == {"A10": "internal", "A20": "internal"}


def test_spelling_cleanup_and_past_affiliation():
    from app import importer
    assert importer.clean_spellings(["Georgios Kokkoris", "Georgios Kokkorис", "georgios kokkoris", "Geórgios Kokkoris", ""]) == [
        "Georgios Kokkoris"]
    cand = {"name": "Michael Vlachogiannis", "institutions": ["University of West Attica"],
            "past_institutions": ["University of Thessaly"], "works_count": 19}
    cur, past = importer.institution_scores(cand, "University of Thessaly", "ΠΑΝΕΠΙΣΤΗΜΙΟ ΘΕΣΣΑΛΙΑΣ")
    assert cur < 0.8 and past == 1.0


def test_single_search_greek_name(env, monkeypatch):
    calls, seen = env
    from app.main import app
    c = TestClient(app)
    people = {
        "A10": {"id": "A10", "name": "Spyros N. Pandis", "orcid": None, "works_count": 400, "cited_by_count": 50000,
                "institutions": ["University of Patras"], "past_institutions": [], "top_topics": ["Aerosols"], "alternative_names": []},
        "A11": {"id": "A11", "name": "Spyros Pandis", "orcid": None, "works_count": 3, "cited_by_count": 4,
                "institutions": ["Some Hospital"], "past_institutions": [], "top_topics": ["Medicine"], "alternative_names": []},
    }
    queries = []
    def search(q, limit=10):
        queries.append(q)
        if q.startswith("A10"):
            return [people["A10"]]
        return [p for p in people.values() if q.lower().split()[-1] in p["name"].lower() or q.lower().split()[0] in p["name"].lower()]
    monkeypatch.setattr(openalex, "search_authors", search)
    monkeypatch.setattr(openalex, "top_works", lambda aid, n=2: [{"title": "Top paper", "year": 2020, "cited_by_count": 9}])

    r = c.get("/api/authors/search", params={"q": "Σπυρίδων Πανδής", "institution": "ΠΑΝΕΠΙΣΤΗΜΙΟ ΠΑΤΡΩΝ"}).json()
    assert r["variants"][:2] == ["Spyros Pandis", "Spyridon Pandis"] and not any("и" in v for v in r["variants"])
    assert r["institution_en"] == "University of Patras"
    assert r["results"][0]["id"] == "A10" and r["results"][0]["suggested"] and r["results"][0]["top_works"]
    assert all(not any("\u0370" <= ch <= "\u03ff" for ch in q) for q in queries)   # OpenAlex only sees Latin spellings

    # Latin name, no institution: no LLM call; the dominant profile (400 works vs 3) is still suggested
    n = len(seen)
    r = c.get("/api/authors/search", params={"q": "Pandis Spyros"}).json()
    assert len(seen) == n and {a["id"] for a in r["results"]} == {"A10", "A11"}
    assert [a["id"] for a in r["results"] if a.get("suggested")] == ["A10"]
    # ... but not when the profiles are comparable
    people["A11"]["works_count"] = 150
    r = c.get("/api/authors/search", params={"q": "Pandis Spyros"}).json()
    assert not any(a.get("suggested") for a in r["results"])
    # With an institution, the surname alone is also searched, so "George" is found for "Georgios"
    people["A30"] = {"id": "A30", "name": "George Kokkoris", "orcid": None, "works_count": 111, "cited_by_count": 900,
                     "institutions": ["National Technical University of Athens"], "past_institutions": [], "top_topics": ["Plasma"], "alternative_names": []}
    queries.clear()
    r = c.get("/api/authors/search", params={"q": "Georgios Kokkoris", "institution": "National Technical University of Athens"}).json()
    assert "Kokkoris" in queries and r["results"][0]["id"] == "A30"
    # ID lookup goes straight through
    r = c.get("/api/authors/search", params={"q": "A10"}).json()
    assert [a["id"] for a in r["results"]] == ["A10"]


def test_suggestion_ignores_other_first_names_and_tiny_duplicates():
    from app import importer
    names, inst = ["Georgios Kokkoris", "George Kokkoris"], "National Technical University of Athens"
    ntua = [inst]
    george = {"id": "A1", "name": "George Kokkoris", "works_count": 111, "institutions": ntua, "alternative_names": []}
    michael = {"id": "A2", "name": "Michael Kokkoris", "works_count": 532, "institutions": ntua, "alternative_names": []}
    dup = {"id": "A3", "name": "Georgios Kokkoris", "works_count": 1, "institutions": ntua, "alternative_names": []}
    assert importer.score_candidate(michael, names, inst, "") < importer.score_candidate(george, names, inst, "") - 0.1
    import app.openalex as oa
    orig = (oa.search_authors, oa.top_works)
    oa.search_authors = lambda q, limit=8: [george, michael, dup]
    oa.top_works = lambda aid, n=2: []
    try:
        out = importer.find_candidates(names, inst, "ΕΜΠ")
    finally:
        oa.search_authors, oa.top_works = orig
    assert out[0]["id"] in ("A1", "A3") and [c["id"] for c in out if c.get("suggested")] == [out[0]["id"]]


def test_legal_paths(monkeypatch):
    from app import legal
    assert legal.literal_identity("«Φαινόμενα  Μεταφοράς»", "φαινομενα μεταφορας")
    assert not legal.literal_identity("Μηχανική Ρευστών", "Φαινόμενα Μεταφοράς") and not legal.literal_identity("", "")
    t = "Φαινόμενα Μεταφοράς"
    assert legal.determine("internal", "Φαινόμενα Μεταφοράς", t, 3, 5, False)["path"] == "identity"
    assert legal.determine("internal", "Μηχανική Ρευστών", t, 40, 55, False)["path"] == "internal_50"
    assert legal.determine("internal", "Μηχανική Ρευστών", t, 40, 45, True)["path"] == "not_met"
    assert legal.determine("external", "Μηχανική Ρευστών", t, 40, 20, True)["path"] == "external_field"
    assert legal.determine("external", "Μηχανική Ρευστών", t, 4, 90, True)["path"] == "not_met"     # record not extensive
    assert legal.determine("external", "Μηχανική Ρευστών", t, 40, 90, False)["path"] == "not_met"  # other field
    assert legal.determine(None, None, t, 40, 90, True)["path"] == "type_missing"


def test_password_protects_changes_not_viewing(env, monkeypatch):
    from app.main import app
    c = TestClient(app)
    d = c.post("/api/disciplines", json={"title": "Robot learning", "description": "RL for manipulation, plus perception for robots."}).json()
    monkeypatch.setenv("ADMIN_PASSWORD", "s3cret")
    c.cookies.clear()
    assert c.get("/api/disciplines").status_code == 200 and c.get(f"/api/disciplines/{d['id']}/experts").status_code == 200
    st = c.get("/api/status").json()
    assert st["auth_required"] and not st["can_edit"]
    assert c.post("/api/disciplines", json={"title": "X discipline", "description": "A description long enough to pass."}).status_code == 401
    assert c.post("/api/pool", json={"author_id": "A1"}).status_code == 401
    assert c.get("/api/authors/search", params={"q": "Pandis"}).status_code == 401
    assert c.post("/api/login", json={"password": "nope"}).status_code == 401
    assert c.post("/api/login", json={"password": "s3cret"}).status_code == 200
    assert c.get("/api/status").json()["can_edit"]
    assert c.post("/api/pool", json={"author_id": "A1"}).status_code == 200
    monkeypatch.setenv("ADMIN_PASSWORD", "changed")   # a new password signs everyone out
    assert c.post("/api/pool", json={"author_id": "A2"}).status_code == 401


def test_refetch_rescore_estimate_and_export(env):
    calls, seen = env
    from app.main import app
    c = TestClient(app)
    d = c.post("/api/disciplines", json={"title": "Robot learning", "description": "RL for manipulation, plus perception for robots."}).json()
    for aid in ("A1", "A2"):
        c.post("/api/pool", json={"author_id": aid})
    est = c.post(f"/api/disciplines/{d['id']}/runs/estimate", json={}).json()
    assert est["to_score"] == 2 and est["reused"] == 0 and est["paper_fetches"] == 0 and est["decomposition_needed"]
    assert est["claude_usd"] > 0
    run = wait_run(c, c.post(f"/api/disciplines/{d['id']}/runs", json={}).json()["run_id"])
    judges = calls_by_kind["judge"]
    est = c.post(f"/api/disciplines/{d['id']}/runs/estimate", json={}).json()
    assert est["to_score"] == 0 and est["reused"] == 2 and est["claude_usd"] == 0
    # Re-fetching papers that turn out identical reuses the scores (no new Claude calls).
    works_before = calls["works"]
    wait_run(c, c.post(f"/api/disciplines/{d['id']}/runs", json={"refetch_papers": True}).json()["run_id"])
    assert calls["works"] == works_before + 2 and calls_by_kind["judge"] == judges
    # Re-score runs Claude again without fetching papers.
    r3 = wait_run(c, c.post(f"/api/disciplines/{d['id']}/runs", json={"rescore": True}).json()["run_id"])
    assert calls["works"] == works_before + 2 and calls_by_kind["judge"] == judges + 2
    row = r3["ranking"][0]["result"]
    assert row["scored_at"] and row["cache"]["fetched_at"] and row["works_fingerprint"]
    assert c.post(f"/api/disciplines/{d['id']}/runs/estimate", json={"rescore": True}).json()["to_score"] == 2
    # Excel export of the ranking.
    x = c.get(f"/api/runs/{r3['id']}/export.xlsx")
    assert x.status_code == 200 and x.content[:2] == b"PK"
    import openpyxl, io
    ws = openpyxl.load_workbook(io.BytesIO(x.content)).active
    assert ws["A4"].value == "#" and ws["I4"].value == "Combined" and ws["B5"].value in ("Ada Lovelace", "Ben Okafor")


def set_settings(monkeypatch, **kw):
    import dataclasses
    from app import embeddings, experts, importer, screening, auth
    new = dataclasses.replace(config.settings, **kw)
    for mod in (config, db, service, llm, openalex, embeddings, experts, importer, screening, auth):
        if hasattr(mod, "settings"):
            monkeypatch.setattr(mod, "settings", new)


def test_tiered_review_and_batch(env, monkeypatch):
    calls, seen = env
    from app.main import app
    c = TestClient(app)
    d = c.post("/api/disciplines", json={"title": "Robot learning", "description": "RL for manipulation, plus perception for robots."}).json()
    for aid in ("A1", "A2", "A3"):
        c.post("/api/pool", json={"author_id": aid})
    # Only the top researcher is reviewed: top 1, and no score near the threshold.
    set_settings(monkeypatch, review_top_n=1, review_band=0.0)
    REVIEW_SCORE[0] = 40
    est = c.post(f"/api/disciplines/{d['id']}/runs/estimate", json={}).json()
    assert est["judge_model"] == "claude-sonnet-5-5" and est["review_model"] == "claude-opus-5-5" and est["reviews"] >= 1
    pr = est["per_researcher"]
    assert pr["sonnet_only"] < pr["opus_only"] and pr["review_one"] < pr["opus_only"]
    assert c.post(f"/api/disciplines/{d['id']}/runs/estimate", json={"batch": True}).json()["claude_usd"] < est["claude_usd"]
    run = wait_run(c, c.post(f"/api/disciplines/{d['id']}/runs", json={}).json()["run_id"])
    assert run["status"] == "done" and calls_by_kind["review"] == 1
    judged = [b for b in seen if b["messages"][0]["content"].startswith("<assessment_input>")]
    assert {b["model"] for b in judged} == {"claude-sonnet-5-5"}
    rev = [b for b in seen if b["messages"][0]["content"].startswith("<review_input>")]
    assert rev[0]["model"] == "claude-opus-5-5" and "\"abstract\":" not in rev[0]["messages"][0]["content"]
    reviewed = [r for r in run["ranking"] if r["result"].get("review")]
    assert len(reviewed) == 1
    rv = reviewed[0]["result"]
    assert rv["subareas"][0]["ai_score"] == 40 and rv["review"]["first_pass"]["subareas"]["Reinforcement learning for robots"] == 85
    assert rv["review"]["reasons"] and rv["overall_percent"] < rv["review"]["first_pass"]["overall_percent"]
    assert {u["task"] for u in db.usage_rows()} >= {"judge", "review", "classify"}

    # Overnight batch: all requests go out as one batch, then the reviews as a second one.
    batches = {}

    def submit(reqs):
        bid = f"b{len(batches)}"
        batches[bid] = reqs
        return bid

    def results(bid, schemas):
        return {cid: llm.call(p, schemas[cid][0], schemas[cid][1]) for cid, p in batches[bid].items()}
    monkeypatch.setattr(llm, "batch_submit", submit)
    monkeypatch.setattr(llm, "batch_status", lambda bid: {"ended": True, "processing": 0, "succeeded": 1, "errored": 0})
    monkeypatch.setattr(llm, "batch_results", results)
    monkeypatch.setattr(service, "BATCH_POLL_SECONDS", 0.01)
    judges = calls_by_kind["judge"]
    run = wait_run(c, c.post(f"/api/disciplines/{d['id']}/runs", json={"rescore": True, "batch": True}).json()["run_id"])
    assert run["status"] == "done" and run["done"] == 3, run
    assert calls_by_kind["judge"] == judges + 3
    assert any(k.startswith("j-") for k in batches["b0"]) and any(k.startswith("c-") for k in batches["b0"])
    assert list(batches["b1"]) and all(k.startswith("r-") for k in batches["b1"])
    assert sum(1 for r in run["ranking"] if r["result"].get("review")) == 1


def test_screening_and_shortlist(env, monkeypatch):
    calls, seen = env
    from app.main import app
    c = TestClient(app)
    d = c.post("/api/disciplines", json={"title": "Robot learning", "description": "RL for manipulation, plus perception for robots."}).json()
    for aid in ("A1", "A2", "A3"):
        c.post("/api/pool", json={"author_id": aid})
    # A pool above the limit cannot be ranked as a whole.
    set_settings(monkeypatch, screen_required_above=2)
    r = c.post(f"/api/disciplines/{d['id']}/runs", json={})
    assert r.status_code == 404 and "screen" in r.json()["detail"]
    sc = c.get(f"/api/disciplines/{d['id']}/screen").json()
    assert sc["pool"] == 3 and sc["estimate"]["profiles_for_ai"] == 3
    c.post(f"/api/disciplines/{d['id']}/screen")
    for _ in range(1500):
        sc = c.get(f"/api/disciplines/{d['id']}/screen").json()
        if not sc["running"]:
            break
        time.sleep(0.02)
    assert sc["counts"]["pool"] == 3 and not sc.get("error"), sc
    row = sc["rows"][0]
    assert row["similarity"] >= 0 and row["ai"] == 70 and row["suggested"]
    screened = [b for b in seen if "<profiles>" in b["messages"][0]["content"]]
    assert screened and screened[0]["model"] == "claude-haiku-5-5" and "\"abstract\":" not in screened[0]["messages"][0]["content"]
    # A second screening reuses the ratings.
    n = len(screened)
    c.post(f"/api/disciplines/{d['id']}/screen")
    for _ in range(1500):
        if not c.get(f"/api/disciplines/{d['id']}/screen").json()["running"]:
            break
        time.sleep(0.02)
    assert len([b for b in seen if "<profiles>" in b["messages"][0]["content"]]) == n
    # Confirm a shortlist of two: rankings and re-scoring cover only those.
    assert c.put(f"/api/disciplines/{d['id']}/shortlist", json={"author_ids": ["A1", "A3"]}).json()["shortlist"]["author_ids"] == ["A1", "A3"]
    assert c.post(f"/api/disciplines/{d['id']}/runs/estimate", json={"rescore": True}).json()["researchers"] == 2
    run = wait_run(c, c.post(f"/api/disciplines/{d['id']}/runs", json={"rescore": True}).json()["run_id"])
    assert sorted(r["author_id"] for r in run["ranking"]) == ["A1", "A3"]


def test_add_to_shortlist_and_rerank_latest(env):
    calls, seen = env
    from app.main import app
    c = TestClient(app)
    d = c.post("/api/disciplines", json={"title": "Robot learning", "description": "RL for manipulation, plus perception for robots."}).json()
    for aid in ("A1", "A2", "A3"):
        c.post("/api/pool", json={"author_id": aid})
    assert c.post(f"/api/disciplines/{d['id']}/runs", json={"scope": "last_run"}).status_code == 404  # no ranking yet
    # Add from the pool without screening; adding twice keeps one entry; removing works.
    sl = c.post(f"/api/disciplines/{d['id']}/shortlist/change", json={"add": ["A1", "A2"]}).json()["shortlist"]["author_ids"]
    assert sl == ["A1", "A2"]
    sl = c.post(f"/api/disciplines/{d['id']}/shortlist/change", json={"add": ["A2", "A3"], "remove": ["A1"]}).json()["shortlist"]["author_ids"]
    assert sl == ["A2", "A3"]
    run = wait_run(c, c.post(f"/api/disciplines/{d['id']}/runs", json={}).json()["run_id"])
    assert sorted(r["author_id"] for r in run["ranking"]) == ["A2", "A3"]
    # Re-rank the latest ranking's researchers in one go.
    est = c.post(f"/api/disciplines/{d['id']}/runs/estimate", json={"scope": "last_run", "rescore": True}).json()
    assert est["researchers"] == 2 and est["to_score"] == 2
    run2 = wait_run(c, c.post(f"/api/disciplines/{d['id']}/runs", json={"scope": "last_run"}).json()["run_id"])
    assert sorted(r["author_id"] for r in run2["ranking"]) == ["A2", "A3"]


def test_subarea_peaks(env):
    calls, seen = env
    res = {"overall_percent": 40.0, "subareas": [{"combined_score": v} for v in (90, 80, 20, 10)]}
    assert service.subarea_criterion(res, {"peak_k": 2, "peak_share": 0.7}) == round(0.7 * 85 + 0.3 * 40, 1)
    assert service.subarea_criterion(res, {"peak_k": 2, "peak_share": 0}) == 40.0
    # never below the weighted mean; at most all but one subarea count as "best"
    assert service.subarea_criterion({"overall_percent": 80.0, "subareas": [{"combined_score": 90}, {"combined_score": 10}]},
                                     {"peak_k": 2, "peak_share": 0.7}) == round(0.7 * 90 + 0.3 * 80, 1)
    from app.main import app
    c = TestClient(app)
    d = c.post("/api/disciplines", json={"title": "Robot learning", "description": "RL for manipulation, plus perception for robots."}).json()
    c.post("/api/pool", json={"author_id": "A1"})
    run = wait_run(c, c.post(f"/api/disciplines/{d['id']}/runs", json={}).json()["run_id"])
    sc = run["ranking"][0]["scores"]
    assert sc["subareas"] > sc["subareas_mean"]          # peaks count more than the plain mean
    assert c.put(f"/api/disciplines/{d['id']}/subarea_aggregation", json={"peak_k": 1, "peak_share": 0}).json()["peak_share"] == 0.0
    judges = calls_by_kind["judge"]
    sc2 = c.get(f"/api/runs/{run['id']}").json()["ranking"][0]["scores"]
    assert sc2["subareas"] == sc2["subareas_mean"] and calls_by_kind["judge"] == judges   # no new AI call
    assert c.put(f"/api/disciplines/{d['id']}/subarea_aggregation").json()["peak_share"] == 0.7


def test_article_share_core_and_broad(env):
    calls, seen = env
    from app.main import app
    c = TestClient(app)
    d = c.post("/api/disciplines", json={"title": "Robot learning", "description": "RL for manipulation, plus perception for robots."}).json()
    c.post("/api/pool", json={"author_id": "A1"})
    run = wait_run(c, c.post(f"/api/disciplines/{d['id']}/runs", json={}).json()["run_id"])
    row = run["ranking"][0]
    # Fake classifier: W1 core, W2 adjacent -> core 50%, core + adjacent 100%; the criterion uses core,
    # the legal test keeps the broad basis.
    assert row["scores"]["articles_core"] == 50 and row["scores"]["articles_broad"] == 100
    assert row["scores"]["articles"] == 50 and (row["scores"]["core_n"], row["scores"]["adjacent_n"], row["scores"]["papers_n"]) == (1, 1, 2)
    assert row["legal"]["in_field_publications"] == 2
    # Adjacent papers at half weight, per discipline, without new AI calls.
    judges = calls_by_kind["judge"]
    assert c.put(f"/api/disciplines/{d['id']}/subarea_aggregation", json={"peak_k": 2, "peak_share": 0.7, "adjacent_weight": 0.5}).json()["adjacent_weight"] == 0.5
    assert c.get(f"/api/runs/{run['id']}").json()["ranking"][0]["scores"]["articles"] == 75.0 and calls_by_kind["judge"] == judges


def test_settings_page(env, monkeypatch):
    calls, seen = env
    from app.main import app
    from app import settings_admin
    c = TestClient(app)
    cfg = c.get("/api/settings").json()
    names = {i["env"] for s in cfg["sections"] for i in s["items"]}
    assert {"COLOR_RED_BELOW", "REVIEW_TOP_N", "MODEL_JUDGE", "SUBAREA_PEAK_K"} <= names
    assert "ANTHROPIC_API_KEY" not in names and all(set(x) == {"env", "set"} for x in cfg["secrets"])
    assert c.get("/api/status").json()["colors"] == {"red_below": 35, "green_from": 70}
    # Change values; they apply at once in every module and win over .env.
    r = c.put("/api/settings", json={"values": {"COLOR_RED_BELOW": 30, "REVIEW_TOP_N": 2, "MODEL_JUDGE": "claude-opus-5-5", "SCREEN_AI": False}})
    assert r.status_code == 200, r.text
    assert c.get("/api/status").json()["colors"]["red_below"] == 30
    assert service.settings.review_top_n == 2 and screening_settings().screen_ai is False
    assert service.settings.model_for("judge") == "claude-opus-5-5"
    assert c.put("/api/settings", json={"values": {"ANTHROPIC_API_KEY": "x"}}).status_code == 422
    assert c.put("/api/settings", json={"values": {"REVIEW_MODE": "sometimes"}}).status_code == 422
    assert c.put("/api/settings", json={"values": {"DB_PATH": "/tmp/x"}}).status_code == 422
    # Back to .env values.
    c.put("/api/settings", json={"values": {"COLOR_RED_BELOW": None, "REVIEW_TOP_N": None, "MODEL_JUDGE": None, "SCREEN_AI": None}})
    assert service.settings.review_top_n == 5 and service.settings.model_for("judge") == "claude-sonnet-5-5"
    # Password protects reading settings too.
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    assert TestClient(app).get("/api/settings").status_code == 401


def screening_settings():
    from app import screening
    return screening.settings


def test_retry_failed_and_merge_into_one_ranking(env, monkeypatch):
    calls, seen = env
    from app.main import app
    c = TestClient(app)
    d = c.post("/api/disciplines", json={"title": "Robot learning", "description": "RL for manipulation, plus perception for robots."}).json()
    for aid in ("A1", "A2", "A3"):
        c.post("/api/pool", json={"author_id": aid})
    real = service.assess_one
    fail = {"A3"}

    def flaky(d_, decomp, aid, *a, **k):
        if aid in fail:
            raise llm.LLMError("rate limit")
        return real(d_, decomp, aid, *a, **k)
    monkeypatch.setattr(service, "assess_one", flaky)
    run = wait_run(c, c.post(f"/api/disciplines/{d['id']}/runs", json={}).json()["run_id"])
    assert run["done"] == 3 and sum(r["status"] == "done" for r in run["ranking"]) == 2
    # Retry fills the gap in the same ranking.
    fail.clear()
    assert c.post(f"/api/runs/{run['id']}/retry").json()["run_id"] == run["id"]
    run = wait_run(c, run["id"])
    assert run["total"] == 3 and sorted(r["author_id"] for r in run["ranking"] if r["status"] == "done") == ["A1", "A2", "A3"]
    assert len(run["ranking"]) == 3
    assert c.post(f"/api/runs/{run['id']}/retry").status_code == 404   # nothing left
    # A separate ranking of one researcher can be merged into the big one.
    c.post("/api/pool", json={"author_id": "A4"})
    small = wait_run(c, c.post(f"/api/disciplines/{d['id']}/runs", json={"author_ids": ["A4", "A1"]}).json()["run_id"])
    assert c.post(f"/api/runs/{run['id']}/merge", json={"other_run": small["id"]}).status_code == 200
    merged = c.get(f"/api/runs/{run['id']}").json()
    assert merged["total"] == 4 and sorted(r["author_id"] for r in merged["ranking"]) == ["A1", "A2", "A3", "A4"]
    assert c.get(f"/api/runs/{small['id']}").status_code == 404
    # Or add researchers straight into the ranking shown.
    c.post("/api/pool", json={"author_id": "A5"})
    assert c.post(f"/api/disciplines/{d['id']}/runs", json={"author_ids": ["A5"], "into_run": run["id"]}).json()["run_id"] == run["id"]
    run = wait_run(c, run["id"])
    assert run["total"] == 5 and len(run["ranking"]) == 5
    assert [r["id"] for r in c.get(f"/api/disciplines/{d['id']}").json()["runs"]] == [run["id"]]


def test_cut_off_answers_are_retried_and_split(env, monkeypatch):
    calls, seen = env
    papers = [{"id": f"W{i}", "title": f"Paper {i}"} for i in range(100)]
    sizes = []

    def fake_parse(task, system, user, schema, effort="medium", model=None):
        batch = json.loads(user.split("<papers>\n")[1].split("\n</papers>")[0])
        sizes.append(len(batch))
        if len(batch) > 50:
            raise llm.CutOff("cut off")
        return llm.InFieldClassification(papers=[llm.PaperVerdict(id=p["id"], verdict="core") for p in batch])
    monkeypatch.setattr(llm, "_parse", fake_parse)
    v = llm.classify_papers("Robot learning", papers)
    # each model is asked twice (one retry), then the chunk is split in two
    assert len(v) == 100 and sizes[-2:] == [50, 50] and sizes[:-2] == [100] * (len(sizes) - 2) and len(sizes) in (4, 6)


def test_delete_ranking_keeps_scores(env):
    calls, seen = env
    from app.main import app
    c = TestClient(app)
    d = c.post("/api/disciplines", json={"title": "Robot learning", "description": "RL for manipulation, plus perception for robots."}).json()
    c.post("/api/pool", json={"author_id": "A1"})
    run = wait_run(c, c.post(f"/api/disciplines/{d['id']}/runs", json={}).json()["run_id"])
    judges = calls_by_kind["judge"]
    assert c.delete(f"/api/runs/{run['id']}").status_code == 200
    assert c.get(f"/api/disciplines/{d['id']}").json()["runs"] == []
    run2 = wait_run(c, c.post(f"/api/disciplines/{d['id']}/runs", json={}).json()["run_id"])
    assert run2["ranking"][0]["status"] == "done" and calls_by_kind["judge"] == judges   # reused, no new AI call


def test_declined_classification_falls_back_then_leaves_papers_unclassified(env, monkeypatch):
    calls, seen = env
    papers = [{"id": f"W{i}", "title": f"Paper {i}"} for i in range(40)]
    used = []
    cheap, mid = config.settings.model_for("classify"), config.settings.model_for("judge")

    def fake_parse(task, system, user, schema, effort="medium", model=None):
        batch = json.loads(user.split("<papers>\n")[1].split("\n</papers>")[0])
        used.append((model, len(batch)))
        if any(p["id"] == "W3" for p in batch):          # a "poison" paper nobody classifies
            raise llm.Declined("declined")
        if model == cheap and any(p["id"] == "W30" for p in batch):   # the cheap model declines, the mid one copes
            raise llm.Declined("declined")
        return llm.InFieldClassification(papers=[llm.PaperVerdict(id=p["id"], verdict="core") for p in batch])
    monkeypatch.setattr(llm, "_parse", fake_parse)
    v = llm.classify_papers("Robot learning", papers)
    assert "W30" in v and "W3" not in v           # W30 via the fallback model; W3's small chunk left out
    assert 30 <= len(v) < 40 and (mid, 40) in used


def test_subareas_entered_by_hand(env):
    calls, seen = env
    from app.main import app
    c = TestClient(app)
    d = c.post("/api/disciplines", json={"title": "Robot learning", "description": "RL for manipulation, plus perception for robots."}).json()
    c.post("/api/pool", json={"author_id": "A1"})
    wait_run(c, c.post(f"/api/disciplines/{d['id']}/runs", json={}).json()["run_id"])
    key = c.get(f"/api/disciplines/{d['id']}").json()["key"]
    assert c.put(f"/api/disciplines/{d['id']}/subareas", json={"subareas": [{"name": "A"}, {"name": "a"}]}).status_code == 404
    dd = c.put(f"/api/disciplines/{d['id']}/subareas", json={"subareas": [
        {"name": "Grasping", "description": "Robotic grasping", "keywords": "grasp, gripper"},
        {"name": "Perception", "description": "Robot vision", "weight": 0}]}).json()
    assert [s["weight"] for s in dd["subareas_manual"]["subareas"]] == [0.5, 0.5] and dd["key"] != key
    assert dd["subareas_manual"]["subareas"][0]["keywords"] == ["grasp", "gripper"]
    decomposes, judges = calls_by_kind["decompose"], calls_by_kind["judge"]
    run = wait_run(c, c.post(f"/api/disciplines/{d['id']}/runs", json={}).json()["run_id"])
    assert calls_by_kind["judge"] == judges + 1 and calls_by_kind["decompose"] == decomposes   # scored again, nothing generated
    assert [s["name"] for s in run["ranking"][0]["result"]["subareas"]] == ["Grasping", "Perception"]
    # Back to Claude's subareas
    dd = c.put(f"/api/disciplines/{d['id']}/subareas", json={"subareas": None}).json()
    assert dd["subareas_manual"] is None and dd["key"] == key


def test_legal_reasons():
    from app import legal
    r = legal.determine("internal", "Μηχανική Ρευστών", "Φαινόμενα Μεταφοράς", 40, 32, True)
    assert r["path"] == "not_met" and "32%" in r["reason"] and r["short"] == "not met: internal, 32% < 50%"
    r = legal.determine("external", "Μηχανική Ρευστών", "Φαινόμενα Μεταφοράς", 3, 10, True)
    assert "only 3 papers" in r["reason"]
    r = legal.determine("external", None, "Φαινόμενα Μεταφοράς", 30, 60, False)
    assert "not entered" in r["reason"] and r["short"] == "not met: not same field"


def test_identity_rule_per_discipline(env):
    calls, seen = env
    from app.main import app
    c = TestClient(app)
    FORMAL[0] = {"relation": "same_subject", "core_coverage": 90}
    try:
        d = c.post("/api/disciplines", json={"title": "Ρομποτική μάθηση", "description": "RL for manipulation, plus perception for robots."}).json()
        c.post("/api/pool", json={"author_id": "A1"})
        TITLE_SAME[0] = True
        c.put("/api/authors/A1/apella", json={"apella_field": "Robot learning"})
        c.put(f"/api/disciplines/{d['id']}/authors/A1/elector_type", json={"elector_type": "internal"})
        run = wait_run(c, c.post(f"/api/disciplines/{d['id']}/runs", json={}).json()["run_id"])
        lg = run["ranking"][0]["legal"]
        assert lg["formal"]["score"] >= 85 and lg["formal"]["same_title"] is True
        assert lg["path"] != "identity" and lg["identity_basis"] is None   # default rule: word for word only
        assert c.put(f"/api/disciplines/{d['id']}/identity_mode", json={"mode": "translation"}).json()["identity_mode"] == "translation"
        lg = c.get(f"/api/runs/{run['id']}").json()["ranking"][0]["legal"]
        assert lg["path"] == "identity" and lg["identity_basis"] == "translation"
        # A near-identical (not translated) subject counts only under "near".
        TITLE_SAME[0] = False
        c.put("/api/authors/A1/apella", json={"apella_field": "Robot learning and control"})
        time.sleep(0.3)
        service.formal_match(service.get_discipline(d["id"]), "Robot learning and control")
        assert c.get(f"/api/runs/{run['id']}").json()["ranking"][0]["legal"]["path"] != "identity"
        c.put(f"/api/disciplines/{d['id']}/identity_mode", json={"mode": "near"})
        lg = c.get(f"/api/runs/{run['id']}").json()["ranking"][0]["legal"]
        assert lg["path"] == "identity" and lg["identity_basis"] == "near"
        assert c.put(f"/api/disciplines/{d['id']}/identity_mode", json={"mode": "bogus"}).status_code == 404
    finally:
        FORMAL[0] = {"relation": "same_field", "core_coverage": 42}
        TITLE_SAME[0] = False


def test_subarea_helpers(env):
    calls, seen = env
    from app.main import app
    c = TestClient(app)
    d = c.post("/api/disciplines", json={"title": "Robot learning", "description": "RL for manipulation, plus perception for robots."}).json()
    sug = c.post(f"/api/disciplines/{d['id']}/subareas/suggest", json={"name": "grasping", "others": ["Manipulation"]}).json()
    assert sug["description"].startswith("Robotic grasping") and "gripper" in sug["keywords"]
    assert c.post(f"/api/disciplines/{d['id']}/subareas/suggest", json={}).status_code == 404
    model = [b for b in seen if "<this_subarea>" in b["messages"][0]["content"]][-1]["model"]
    assert model == config.settings.model_for("suggest") and "haiku" in model
    chk = c.post(f"/api/disciplines/{d['id']}/subareas/check", json={"subareas": [{"name": "Grasping"}, {"name": "Manipulation"}]}).json()
    assert [(o["first"], o["second"]) for o in chk["overlaps"]] == [("Grasping", "Manipulation")]   # unknown names dropped
    assert chk["missing"][0]["topic"] == "Perception"


def test_parent_subject_and_override_for_externals(env):
    calls, seen = env
    from app.main import app
    c = TestClient(app)
    FORMAL[0] = {"relation": "same_branch", "core_coverage": 20}
    PARENT[0] = True
    try:
        d = c.post("/api/disciplines", json={"title": "Robot learning", "description": "RL for manipulation, plus perception for robots."}).json()
        c.post("/api/pool", json={"author_id": "A1"})
        c.put("/api/authors/A1/apella", json={"apella_field": "Computer Science"})
        c.put(f"/api/disciplines/{d['id']}/authors/A1/elector_type", json={"elector_type": "external"})
        run = wait_run(c, c.post(f"/api/disciplines/{d['id']}/runs", json={}).json()["run_id"])
        lg = c.get(f"/api/runs/{run['id']}").json()["ranking"][0]["legal"]
        assert lg["formal"]["score"] < 60 and lg["formal"]["parent"] is True
        assert lg["same_scientific_field"] is True and lg["same_field_basis"] == "parent"
        assert lg["path"] == ("external_field" if lg["extensive_record"] else "not_met")
        # The committee overrides it, with a justification on record.
        assert c.put(f"/api/disciplines/{d['id']}/authors/A1/same_field", json={"value": False}).status_code == 422
        c.put(f"/api/disciplines/{d['id']}/authors/A1/same_field", json={"value": False, "note": "Works on theory only."})
        lg = c.get(f"/api/runs/{run['id']}").json()["ranking"][0]["legal"]
        assert lg["same_scientific_field"] is False and lg["same_field_basis"] == "manual" and lg["path"] == "not_met"
        assert "Works on theory only." in lg["reason"]
        c.put(f"/api/disciplines/{d['id']}/authors/A1/same_field", json={"value": None})
        assert c.get(f"/api/runs/{run['id']}").json()["ranking"][0]["legal"]["same_field_basis"] == "parent"
        # The grey-zone list: the AI's answer, then the committee's ruling, reused without new calls.
        subj = c.get(f"/api/disciplines/{d['id']}/subjects").json()["subjects"]
        assert [(x["subject"], x["ai_parent"], x["decision"]) for x in subj] == [("Computer Science", True, None)]
        parents = calls_by_kind.get("parent", 0)
        c.put(f"/api/disciplines/{d['id']}/subjects", json={"apella_norm": subj[0]["apella_norm"], "decision": False})
        lg = c.get(f"/api/runs/{run['id']}").json()["ranking"][0]["legal"]
        assert lg["same_field_basis"] == "parent_rejected" and lg["path"] == "not_met"
        c.put(f"/api/disciplines/{d['id']}/subjects", json={"apella_norm": subj[0]["apella_norm"], "decision": True})
        assert c.get(f"/api/runs/{run['id']}").json()["ranking"][0]["legal"]["same_field_basis"] == "parent_confirmed"
        # A later ranking after a text edit reuses the stored answer: no new parent question.
        c.put(f"/api/disciplines/{d['id']}", json={"title": "Robot learning", "description": "RL for manipulation and perception for robots."})
        wait_run(c, c.post(f"/api/disciplines/{d['id']}/runs", json={}).json()["run_id"])
        assert calls_by_kind.get("parent", 0) == parents
    finally:
        FORMAL[0] = {"relation": "same_field", "core_coverage": 42}
        PARENT[0] = False


def test_legal_basis_per_discipline(env):
    calls, seen = env
    from app.main import app
    c = TestClient(app)
    d = c.post("/api/disciplines", json={"title": "Robot learning", "description": "RL for manipulation, plus perception for robots."}).json()
    c.post("/api/pool", json={"author_id": "A1"})
    c.put(f"/api/disciplines/{d['id']}/authors/A1/elector_type", json={"elector_type": "internal"})
    run = wait_run(c, c.post(f"/api/disciplines/{d['id']}/runs", json={}).json()["run_id"])
    lg = run["ranking"][0]["legal"]
    assert (lg["in_field_publications"], lg["in_field_percent"], lg["share_basis"]) == (2, 100, "broad")
    judges = calls_by_kind["judge"]
    assert c.put(f"/api/disciplines/{d['id']}/legal_basis", json={"basis": "core"}).json()["legal_basis"] == "core"
    lg = c.get(f"/api/runs/{run['id']}").json()["ranking"][0]["legal"]
    assert (lg["in_field_publications"], lg["in_field_percent"], lg["share_basis"]) == (1, 50, "core")
    assert calls_by_kind["judge"] == judges                     # no new AI calls
    assert c.put(f"/api/disciplines/{d['id']}/legal_basis", json={"basis": "x"}).status_code == 404
