# Researcher-to-field matcher

A small web app that estimates how well a researcher's publications match a scientific field,
for use by a discipline committee.

1. **Find the researcher** by name, ORCID iD or OpenAlex author ID. Names are ambiguous, so the app
   lists candidates (institution, ORCID, paper count, top topics) and you pick one.
2. **Collect their papers** (title, abstract, keywords, topics) from [OpenAlex](https://openalex.org).
   They are cached in a local SQLite database and re-fetched only when older than `CACHE_MAX_AGE_DAYS`
   (default 30) or when you tick "Re-fetch".
3. **Describe the field.** Claude breaks the description into 3-8 weighted subareas.
4. **Score.** For each subarea:
   - *Similarity score*: text similarity between the subarea and each paper (sentence-transformers if
     installed, otherwise built-in TF-IDF); the mean of the 5 closest papers, mapped to 0-100.
   - *Claude score*: Claude reads the 8 most similar papers per subarea plus a profile of the whole
     record and scores 0-100 with a short justification citing papers.
   - *Combined* = `AI_WEIGHT` x Claude + (1 - `AI_WEIGHT`) x similarity (default 0.6 / 0.4).
   The overall percentage is the subarea scores weighted by subarea importance.

Every assessment is saved and listed under "Recent assessments".

## Run locally

Requires Python 3.10+.

```bash
python -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt
# optional, better similarity (downloads ~100 MB of PyTorch + model):
# pip install -r requirements-embeddings.txt
cp .env.example .env                  # Windows: copy .env.example .env
# edit .env and set ANTHROPIC_API_KEY (get one at https://console.anthropic.com)
uvicorn app.main:app --reload
```

Open http://127.0.0.1:8000.

An OpenAlex key is optional; a free one (https://openalex.org) raises the daily budget tenfold.

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

The tests fake both OpenAlex and Claude, so they need no network or key.

## Notes and open choices

- **Model**: `claude-opus-5-5` by default (`CLAUDE_MODEL`). Each assessment makes two Claude calls.
  If Claude declines a request, the API's server-side fallback retries it on another model.
- **Google Scholar** has no public API, so Scholar profiles cannot be used directly; ORCID iDs work.
- The similarity-to-percent calibration (`CALIBRATION` in `app/embeddings.py`) is a first guess and
  should be tuned on a few researchers whose fit the committee already knows.
- Secrets live only in `.env`, which is git-ignored. The SQLite cache in `data/` is also git-ignored.

## Layout

```
app/openalex.py    author search and paper fetch
app/db.py          SQLite cache (authors, papers, embeddings, assessments)
app/embeddings.py  similarity (sentence-transformers or TF-IDF)
app/llm.py         Claude: field decomposition and match judgment
app/service.py     the scoring pipeline
app/main.py        FastAPI routes
app/static/        the web page
```
