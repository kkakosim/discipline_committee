"""FastAPI app: JSON API plus a single-page UI."""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import auth, db, experts, importer, llm, openalex, screening, service, settings_admin
from .config import settings

STATIC = Path(__file__).parent / "static"
AUTHOR_ID = r"^A\d+$"


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings_admin.apply()  # changes made on the Settings page override .env
    service.mark_interrupted_runs()
    service.resume_batch_runs()
    experts.mark_interrupted()
    with db.connect() as c:  # matching and adding run in-process; a restart stops them
        c.execute("UPDATE imports SET status = 'failed', error = 'Interrupted by a server restart' WHERE status = 'matching'")
        c.execute("UPDATE import_rows SET status = 'error', error = 'Interrupted by a server restart' "
                  "WHERE status IN ('pending', 'adding')")
    yield


app = FastAPI(title="Researcher-to-discipline matcher", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.middleware("http")
async def require_sign_in(request: Request, call_next):
    """Viewing is public; changes and anything that spends API money need the password (auth.py)."""
    if auth.needs_auth(request.method, request.url.path) and not auth.valid(request.cookies.get(auth.COOKIE)):
        return JSONResponse({"detail": "Sign in to make changes."}, status_code=401)
    return await call_next(request)


class LoginIn(BaseModel):
    password: str = Field(max_length=200)


@app.post("/api/login")
def login(body: LoginIn, request: Request):
    if not auth.check_password(body.password):
        import time as _t
        _t.sleep(1)  # slows down guessing
        raise HTTPException(401, "Wrong password" if auth.enabled() else "No password is set on the server")
    resp = JSONResponse({"ok": True})
    https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    resp.set_cookie(auth.COOKIE, auth.make_token(), max_age=auth.MAX_AGE, httponly=True, samesite="strict", secure=https)
    return resp


@app.post("/api/logout")
def logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(auth.COOKIE)
    return resp


def _guard(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except service.NotFound as e:
        raise HTTPException(404, str(e))
    except (openalex.OpenAlexError, llm.LLMError) as e:
        raise HTTPException(502, str(e))


class DisciplineIn(BaseModel):
    title: str = Field(min_length=2, max_length=200)
    description: str = Field(min_length=20, max_length=8000)


class PoolAdd(BaseModel):
    author_id: str = Field(pattern=AUTHOR_ID)


class BaselineIn(BaseModel):
    author_id: str | None = Field(default=None, pattern=AUTHOR_ID)  # None clears the baseline


class ApellaIn(BaseModel):
    apella_field: str | None = Field(default=None, max_length=500)


class ExpertAdd(BaseModel):
    author_id: str = Field(pattern=AUTHOR_ID)


class ExpertEdit(BaseModel):
    heading_name: str | None = Field(default=None, max_length=300)
    heading_institution: str | None = Field(default=None, max_length=300)
    justification: str | None = Field(default=None, max_length=10000)


class ImportSearch(BaseModel):
    q: str = Field(min_length=3, max_length=200)


class ImportAdd(BaseModel):
    # row number (as a string key) -> OpenAlex author id, or null to skip the row
    choices: dict[str, str | None]
    expert_discipline_id: int | None = None


class RunIn(BaseModel):
    author_ids: list[str] | None = None  # None or empty: the whole pool
    refetch_papers: bool = False   # fetch papers from OpenAlex again (costs OpenAlex credit)
    rescore: bool = False          # run Claude again even if a valid result exists
    force_refresh: bool = False    # older clients: both of the above
    scope: str | None = None       # "last_run": the researchers of the discipline's latest ranking
    batch: bool = False            # send Claude requests as one batch: half price, results within 24 h (usually 1 h)
    into_run: int | None = None    # add the researchers to this ranking instead of starting a new one


class MergeIn(BaseModel):
    other_run: int


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/status")
def status(request: Request):
    from .config import TASKS
    return {"auth_required": auth.enabled(), "can_edit": auth.valid(request.cookies.get(auth.COOKIE)),"model": service.settings.claude_model, "models": {t: service.settings.model_for(t) for t in TASKS},
            "claude_key_configured": service.settings.llm_available,
            "openalex_key_configured": bool(service.settings.openalex_api_key), "ai_weight": service.settings.ai_weight,
            "colors": {"red_below": service.settings.color_red_below, "green_from": service.settings.color_green_from},
            "busy": service.busy()}


class SettingsIn(BaseModel):
    values: dict[str, str | int | float | bool | None]


@app.get("/api/settings")
def get_settings():
    return settings_admin.describe()


@app.put("/api/settings")
def put_settings(body: SettingsIn):
    try:
        return settings_admin.update(body.values)
    except ValueError as e:
        raise HTTPException(422, str(e))


# ---- disciplines ----

@app.get("/api/disciplines")
def list_disciplines():
    return {"results": db.list_disciplines()}


@app.post("/api/disciplines")
def create_discipline(d: DisciplineIn):
    return db.create_discipline(d.title.strip(), d.description.strip())


@app.get("/api/disciplines/{did}")
def get_discipline(did: int):
    d = _guard(service.get_discipline, did)
    return {**d, "runs": db.list_runs(did), "elector_types": db.elector_types(did)}


class WeightsIn(BaseModel):
    formal: float = Field(ge=0, le=1)
    subareas: float = Field(ge=0, le=1)
    articles: float = Field(ge=0, le=1)


class SubaggIn(BaseModel):
    peak_k: int = Field(ge=1, le=10)
    peak_share: float = Field(ge=0, le=1)
    adjacent_weight: float | None = Field(default=None, ge=0, le=1)  # article share: weight of adjacent papers


@app.put("/api/disciplines/{did}/subarea_aggregation")
def set_subagg(did: int, body: SubaggIn | None = None):
    """How subarea scores combine into the subarea criterion (peaks vs mean); no body resets to .env."""
    _guard(service.get_discipline, did)
    db.set_subagg(did, body.model_dump(exclude_none=True) if body else None)
    return _guard(service.get_discipline, did)["subagg_effective"]


class LegalBasisIn(BaseModel):
    basis: str | None = None   # core | broad; None: LEGAL_SHARE_BASIS from .env


@app.put("/api/disciplines/{did}/legal_basis")
def put_legal_basis(did: int, body: LegalBasisIn):
    return {"legal_basis": _guard(service.set_legal_basis, did, body.basis)["legal_basis_effective"]}


class IdentityIn(BaseModel):
    mode: str | None = None   # literal | translation | near; None: the .env default


@app.put("/api/disciplines/{did}/identity_mode")
def put_identity_mode(did: int, body: IdentityIn):
    return {"identity_mode": _guard(service.set_identity_mode, did, body.mode)["identity_mode_effective"]}


@app.put("/api/disciplines/{did}/weights")
def set_weights(did: int, body: WeightsIn | None = None):
    """Balance of the combined score for this discipline (the triangle control); no body resets to .env."""
    _guard(service.get_discipline, did)
    w = service.normalize_weights(body.model_dump()) if body else None
    db.set_weights(did, w)
    return {"weights": w or service.default_weights(), "default": w is None}


@app.put("/api/disciplines/{did}")
def update_discipline(did: int, d: DisciplineIn):
    _guard(service.get_discipline, did)
    return db.update_discipline(did, d.title.strip(), d.description.strip())


@app.delete("/api/disciplines/{did}")
def delete_discipline(did: int):
    db.delete_discipline(did)
    return {"ok": True}


class SubareaIn(BaseModel):
    name: str
    description: str = ""
    weight: float = 0
    keywords: list[str] | str = []


class SubareasIn(BaseModel):
    subareas: list[SubareaIn] | None = None   # None: back to the subareas Claude generates


@app.put("/api/disciplines/{did}/subareas")
def put_subareas(did: int, body: SubareasIn):
    return _guard(service.set_subareas, did, [s.model_dump() for s in body.subareas] if body.subareas is not None else None)


class SuggestIn(BaseModel):
    name: str = ""
    description: str = ""
    keywords: list[str] | str = []
    others: list[str] = []


@app.post("/api/disciplines/{did}/subareas/suggest")
def suggest_subarea(did: int, body: SuggestIn):
    try:
        return _guard(service.suggest_subarea, did, body.name, body.description, body.keywords, body.others)
    except llm.LLMError as e:
        raise HTTPException(502, str(e))


@app.post("/api/disciplines/{did}/subareas/check")
def check_subareas(did: int, body: SubareasIn):
    try:
        return _guard(service.check_subareas, did, [s.model_dump() for s in (body.subareas or [])])
    except llm.LLMError as e:
        raise HTTPException(502, str(e))


@app.post("/api/disciplines/{did}/analyze")
def analyze_discipline(did: int):
    d = _guard(service.get_discipline, did)
    return _guard(service.ensure_decomposition, d).model_dump()


@app.get("/api/disciplines/{did}/discover")
def discover(did: int, since_years: int = 10, limit: int = 25):
    return {"results": _guard(service.discover, did, max(1, min(since_years, 50)), max(1, min(limit, 50)))}


@app.post("/api/disciplines/{did}/runs")
def start_run(did: int, body: RunIn):
    ids = [a for a in (body.author_ids or []) if a]
    if any(not a.startswith("A") or not a[1:].isdigit() for a in ids):
        raise HTTPException(422, "Invalid researcher id")
    if body.into_run:
        if not ids:
            raise HTTPException(422, "Select the researchers to add to the ranking")
        return {"run_id": _guard(service.add_to_run, body.into_run, ids, body.refetch_papers or body.force_refresh,
                                 body.rescore or body.force_refresh)}
    return {"run_id": _guard(service.start_run, did, ids or None, body.refetch_papers or body.force_refresh,
                             body.rescore or body.force_refresh, body.batch, body.scope)}


@app.get("/api/runs/{run_id}/export.xlsx")
def export_run(run_id: int):
    from urllib.parse import quote
    data, name = _guard(service.export_run_xlsx, run_id)
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f"attachment; filename=ranking-{run_id}.xlsx; filename*=UTF-8''{quote(name)}"})


@app.post("/api/disciplines/{did}/runs/estimate")
def estimate_run(did: int, body: RunIn):
    ids = [a for a in (body.author_ids or []) if a]
    return _guard(service.estimate_run, did, ids or None, body.refetch_papers or body.force_refresh,
                  body.rescore or body.force_refresh, body.batch, body.scope)


class ShortlistIn(BaseModel):
    author_ids: list[str] | None = None  # None clears the shortlist


@app.get("/api/disciplines/{did}/screen")
def get_screen(did: int):
    return _guard(screening.get, did)


@app.post("/api/disciplines/{did}/screen")
def start_screen(did: int):
    return _guard(screening.start, did)


@app.put("/api/disciplines/{did}/shortlist")
def set_shortlist(did: int, body: ShortlistIn):
    if body.author_ids is not None and any(not a.startswith("A") or not a[1:].isdigit() for a in body.author_ids):
        raise HTTPException(422, "Invalid researcher id")
    return _guard(screening.set_shortlist, did, body.author_ids)


class ShortlistChange(BaseModel):
    add: list[str] = []
    remove: list[str] = []


@app.post("/api/disciplines/{did}/shortlist/change")
def change_shortlist(did: int, body: ShortlistChange):
    if any(not a.startswith("A") or not a[1:].isdigit() for a in body.add + body.remove):
        raise HTTPException(422, "Invalid researcher id")
    return _guard(screening.change_shortlist, did, body.add, body.remove)


@app.get("/api/runs/{run_id}")
def get_run(run_id: int):
    return _guard(service.run_report, run_id)


@app.post("/api/runs/{run_id}/retry")
def retry_run(run_id: int):
    return {"run_id": _guard(service.retry_failed, run_id)}


@app.delete("/api/runs/{run_id}")
def delete_run(run_id: int):
    _guard(service.delete_run, run_id)
    return {"deleted": run_id}


@app.post("/api/runs/{run_id}/merge")
def merge_run(run_id: int, body: MergeIn):
    _guard(service.merge_runs, run_id, body.other_run)
    return {"run_id": run_id}


@app.post("/api/runs/{run_id}/baseline")
def set_baseline(run_id: int, body: BaselineIn):
    return _guard(service.set_baseline, run_id, body.author_id)


# ---- subject matter experts ----

@app.get("/api/disciplines/{did}/experts")
def list_experts(did: int):
    d = _guard(service.get_discipline, did)
    rows = experts.annotate(d, db.list_experts(did))
    for e in rows:
        e["legal"] = experts.legal_for(e, d)
    return {"results": rows}


@app.post("/api/disciplines/{did}/experts")
def add_expert(did: int, body: ExpertAdd):
    _guard(experts.mark, did, body.author_id)
    return {"ok": True}


@app.post("/api/disciplines/{did}/experts/generate")
def generate_expert_texts(did: int):
    """Write the Greek texts of all experts that need one, in one go."""
    return {"queued": _guard(experts.generate_pending, did)}


@app.post("/api/disciplines/{did}/experts/{author_id}/regenerate")
def regenerate_expert(did: int, author_id: str):
    _guard(experts.regenerate, did, author_id)
    return {"ok": True}


@app.put("/api/disciplines/{did}/experts/{author_id}")
def edit_expert(did: int, author_id: str, body: ExpertEdit):
    fields = {k: v.strip() for k, v in body.model_dump().items() if v is not None}
    if fields:
        db.upsert_expert(did, author_id, **fields, edited=1)
    return {"ok": True}


@app.delete("/api/disciplines/{did}/experts/{author_id}")
def remove_expert(did: int, author_id: str):
    db.delete_expert(did, author_id)
    return {"ok": True}


@app.get("/api/disciplines/{did}/experts/document")
def experts_document(did: int):
    return _guard(experts.justification_document, did)


@app.get("/api/disciplines/{did}/experts/export.docx")
def export_experts(did: int):
    data = _guard(experts.export_docx, did)
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    headers={"Content-Disposition": f'attachment; filename="experts-justification-discipline-{did}.docx"'})


# ---- bulk import ----

@app.post("/api/imports")
async def create_import(request: Request, filename: str = "register.xlsx", discipline_id: int | None = None,
                        elector_type: str | None = None):
    data = await request.body()
    if not data or len(data) > 10 * 1024 * 1024:
        raise HTTPException(400, "Upload an .xlsx file of at most 10 MB")
    if elector_type not in (None, "", "internal", "external"):
        raise HTTPException(422, "elector_type must be internal or external")
    try:
        return {"import_id": importer.create_import(filename[:200], data, discipline_id, elector_type or None)}
    except service.NotFound as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception:
        raise HTTPException(400, "Could not read the file: is it an .xlsx workbook?")


@app.get("/api/imports")
def list_imports():
    return {"results": db.list_imports()}


@app.get("/api/imports/{import_id}")
def get_import(import_id: int):
    imp = db.get_import(import_id)
    if imp is None:
        raise HTTPException(404, "Import not found")
    return imp


@app.post("/api/imports/{import_id}/rows/{row_no}/search")
def search_import_row(import_id: int, row_no: int, body: ImportSearch):
    return {"candidates": _guard(importer.manual_search, import_id, row_no, body.q.strip())}


@app.post("/api/imports/{import_id}/add")
def add_import(import_id: int, body: ImportAdd):
    choices: dict[int, str | None] = {}
    for k, v in body.choices.items():
        if not k.isdigit() or (v is not None and not (v.startswith("A") and v[1:].isdigit())):
            raise HTTPException(422, "Invalid choice")
        choices[int(k)] = v
    _guard(importer.add_chosen, import_id, choices, body.expert_discipline_id)
    return {"ok": True}


@app.delete("/api/imports/{import_id}")
def delete_import(import_id: int):
    db.delete_import(import_id)
    return {"ok": True}


# ---- researchers ----

@app.get("/api/authors/search")
def search_authors(q: str, institution: str = ""):
    """Name (Greek or Latin, either order), ORCID iD or OpenAlex ID; optional institution narrows the ranking."""
    if len(q.strip()) < 3:
        raise HTTPException(400, "Enter at least 3 characters")
    pool = set(db.pool_ids())
    res = _guard(importer.search_person, q, institution)
    res["results"] = [{**a, "in_pool": a["id"] in pool} for a in res.pop("candidates")]
    return res


@app.get("/api/pool")
def list_pool():
    return {"results": db.list_pool()}


@app.post("/api/pool")
def add_to_pool(body: PoolAdd):
    return _guard(service.add_to_pool, body.author_id)


class ElectorTypeIn(BaseModel):
    elector_type: str | None = Field(default=None, pattern="^(internal|external)?$")


@app.get("/api/disciplines/{did}/subjects")
def get_subjects(did: int):
    return {"subjects": _guard(service.discipline_subjects, did)}


class SubjectDecisionIn(BaseModel):
    apella_norm: str
    decision: bool | None = None   # True: contains the discipline; False: does not; None: the AI's answer applies


@app.put("/api/disciplines/{did}/subjects")
def put_subject(did: int, body: SubjectDecisionIn):
    _guard(service.set_subject_decision, did, body.apella_norm, body.decision)
    return {"subjects": _guard(service.discipline_subjects, did)}


class SameFieldIn(BaseModel):
    value: bool | None = None          # None: no override (the formal match decides)
    note: str = Field(default="", max_length=1000)


@app.put("/api/disciplines/{did}/authors/{author_id}/same_field")
def set_same_field(did: int, author_id: str, body: SameFieldIn):
    """The committee's own answer to "same scientific field" for this researcher, with a note kept on record."""
    _guard(service.get_discipline, did)
    if body.value is not None and not body.note.strip():
        raise HTTPException(422, "Write a short justification for the override")
    db.set_same_field_override(did, author_id, body.value, body.note if body.value is not None else None)
    return {"ok": True}


@app.put("/api/disciplines/{did}/authors/{author_id}/elector_type")
def set_elector_type(did: int, author_id: str, body: ElectorTypeIn):
    """Internal or external is a property of the researcher within one discipline."""
    _guard(service.get_discipline, did)
    db.set_elector_type(did, author_id, body.elector_type or None)
    return {"ok": True}


@app.put("/api/authors/{author_id}/apella")
def set_apella(author_id: str, body: ApellaIn):
    db.set_apella_field(author_id, (body.apella_field or "").strip())
    service.refresh_formal_matches(author_id)  # new subject: score it against every discipline
    return {"ok": True}


@app.delete("/api/pool/{author_id}")
def remove_from_pool(author_id: str):
    db.set_in_pool(author_id, False)
    return {"ok": True}
