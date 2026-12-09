"""FastAPI app: JSON API plus a single-page UI."""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import db, experts, llm, openalex, service
from .config import settings

STATIC = Path(__file__).parent / "static"
AUTHOR_ID = r"^A\d+$"


@asynccontextmanager
async def lifespan(app: FastAPI):
    service.mark_interrupted_runs()
    experts.mark_interrupted()
    yield


app = FastAPI(title="Researcher-to-discipline matcher", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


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


class RunIn(BaseModel):
    author_ids: list[str] | None = None  # None or empty: the whole pool
    force_refresh: bool = False


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/status")
def status():
    return {"model": settings.claude_model, "claude_key_configured": settings.llm_available,
            "openalex_key_configured": bool(settings.openalex_api_key), "ai_weight": settings.ai_weight}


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
    return {**d, "runs": db.list_runs(did)}


@app.put("/api/disciplines/{did}")
def update_discipline(did: int, d: DisciplineIn):
    _guard(service.get_discipline, did)
    return db.update_discipline(did, d.title.strip(), d.description.strip())


@app.delete("/api/disciplines/{did}")
def delete_discipline(did: int):
    db.delete_discipline(did)
    return {"ok": True}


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
    return {"run_id": _guard(service.start_run, did, ids or None, body.force_refresh)}


@app.get("/api/runs/{run_id}")
def get_run(run_id: int):
    return _guard(service.run_report, run_id)


@app.post("/api/runs/{run_id}/baseline")
def set_baseline(run_id: int, body: BaselineIn):
    return _guard(service.set_baseline, run_id, body.author_id)


# ---- subject matter experts ----

@app.get("/api/disciplines/{did}/experts")
def list_experts(did: int):
    _guard(service.get_discipline, did)
    return {"results": db.list_experts(did)}


@app.post("/api/disciplines/{did}/experts")
def add_expert(did: int, body: ExpertAdd):
    _guard(experts.mark, did, body.author_id)
    return {"ok": True}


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


@app.get("/api/disciplines/{did}/experts/export.docx")
def export_experts(did: int):
    data = _guard(experts.export_docx, did)
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    headers={"Content-Disposition": f'attachment; filename="experts-discipline-{did}.docx"'})


# ---- researchers ----

@app.get("/api/authors/search")
def search_authors(q: str):
    if len(q.strip()) < 3:
        raise HTTPException(400, "Enter at least 3 characters")
    pool = set(db.pool_ids())
    return {"results": [{**a, "in_pool": a["id"] in pool} for a in _guard(openalex.search_authors, q)]}


@app.get("/api/pool")
def list_pool():
    return {"results": db.list_pool()}


@app.post("/api/pool")
def add_to_pool(body: PoolAdd):
    return _guard(service.add_to_pool, body.author_id)


@app.put("/api/authors/{author_id}/apella")
def set_apella(author_id: str, body: ApellaIn):
    db.set_apella_field(author_id, (body.apella_field or "").strip())
    return {"ok": True}


@app.delete("/api/pool/{author_id}")
def remove_from_pool(author_id: str):
    db.set_in_pool(author_id, False)
    return {"ok": True}
