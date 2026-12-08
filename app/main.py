"""FastAPI app: JSON API plus a single-page UI."""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import db, llm, openalex, service
from .config import settings

STATIC = Path(__file__).parent / "static"
app = FastAPI(title="Researcher-to-field matcher")
app.mount("/static", StaticFiles(directory=STATIC), name="static")


class AssessRequest(BaseModel):
    author_id: str = Field(pattern=r"^A\d+$")
    field_description: str = Field(min_length=20, max_length=8000)
    force_refresh: bool = False


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/status")
def status():
    return {"model": settings.claude_model, "claude_key_configured": settings.llm_available,
            "openalex_key_configured": bool(settings.openalex_api_key), "ai_weight": settings.ai_weight}


@app.get("/api/authors/search")
def search_authors(q: str):
    if len(q.strip()) < 3:
        raise HTTPException(400, "Enter at least 3 characters")
    try:
        return {"results": openalex.search_authors(q)}
    except openalex.OpenAlexError as e:
        raise HTTPException(502, str(e))


@app.post("/api/assess")
def assess(req: AssessRequest):
    try:
        return service.assess(req.author_id, req.field_description, req.force_refresh)
    except openalex.OpenAlexError as e:
        raise HTTPException(502, str(e))
    except llm.LLMError as e:
        raise HTTPException(502, str(e))
    except service.NoWorksError as e:
        raise HTTPException(404, str(e))


@app.get("/api/assessments")
def assessments():
    return {"results": db.list_assessments()}


@app.get("/api/assessments/{assessment_id}")
def assessment(assessment_id: int):
    r = db.get_assessment(assessment_id)
    if r is None:
        raise HTTPException(404, "Not found")
    return r
