# Researcher-to-discipline matcher

A small web app for a discipline committee: it ranks researchers by how well their publications
match a scientific discipline.

## How it works

- **Disciplines.** Save a discipline as a title and description; edit it any time. Claude breaks the
  text into 3-8 weighted subareas (re-generated only after an edit).
- **Researcher pool.** Add researchers by name, ORCID iD or OpenAlex author ID. Names are ambiguous,
  so the app lists candidates (institution, ORCID, paper count, topics) and you pick. Their papers
  (title, abstract, keywords, topics) come from [OpenAlex](https://openalex.org) and are cached in
  SQLite, re-fetched when older than `CACHE_MAX_AGE_DAYS` (default 30).
- **Import from Excel.** Upload a register (e.g. the external electors list). Greek names are turned
  into likely English spellings, each row gets a short list of OpenAlex candidates (affiliation,
  topics, top papers), and you pick, skip or search by hand before anything is added.
- **Find researchers.** For a discipline, OpenAlex suggests authors with the most recent papers
  matching its subareas; add the ones you want to the pool.
- **Baseline.** In a finished ranking, pick one researcher as the baseline: everyone scoring at or
  above them gets a justification of why they are equally or more relevant, without naming them.
- **Legal criteria.** The committee's rules for same-subject electors live in
  `rules/elector_rules.md` (path set by `ELECTOR_RULES_PATH`). Each researcher is internal or
  external; the tool checks literal identity of the APELLA subject, the share of work in the
  discipline (≥50% for internal electors) and, for external ones, same scientific field plus an
  extensive record, and shows which path applies.
- **Access.** Viewing is public; set `ADMIN_PASSWORD` in `.env` so that adding or changing anything
  (and every call that costs API credit) needs **Sign in to edit**. Required on a server.
- **Three criteria.** Per discipline, each researcher gets a formal-title score (APELLA subject vs the
  discipline; identical = 100), the subarea analysis and the article share, plus a combined score
  whose balance is set per discipline with a triangle control (default 50/30/20 in `.env`).
  Internal / External and Expert are set per discipline.
- **Filter and sort.** Researcher lists filter as you type (names and affiliations, Greek or Latin,
  accents ignored) and sort by surname; the listing has an "Experts only" filter.
- **Subject matter experts.** Per discipline, tick **Expert** on researchers in the listing. Each gets a Greek justification in the committee template's structure (paper counts, share
  in the discipline, citations, 5 indicative publications), editable, and the list downloads as a
  Word document. Every researcher can carry their formal APELLA subject.
- **Screen a large pool.** Before ranking, **Screen pool** compares every researcher's stored papers with
  the discipline (free) and rates short profiles of those who pass with the cheapest model (cents for
  hundreds). You tick and confirm a shortlist; rankings and re-scoring then cover only it.
- **Tiered scoring.** Sonnet scores everyone; Opus checks the top of the ranking and borderline cases
  ("checked twice"). **Overnight (half price)** sends a ranking through the Batch API.
- **Rank.** Score the whole pool, or only selected researchers, against a discipline. Runs work in
  the background with a progress bar; every run is kept in the discipline's history. A researcher
  already scored against the same discipline text and papers is not re-scored (no extra Claude cost)
  unless you tick "Re-fetch".

### Scoring

For each subarea:

- *Similarity score*: text similarity between the subarea and each paper (sentence-transformers if
  installed, otherwise built-in TF-IDF); the mean of the 5 closest papers, mapped to 0-100.
- *Claude score*: Claude reads the 8 most similar papers per subarea plus a profile of the whole
  record and scores 0-100 with a short justification citing papers.
- *Combined* = `AI_WEIGHT` x Claude + (1 - `AI_WEIGHT`) x similarity (default 0.6 / 0.4).

The overall percentage is the subarea scores weighted by subarea importance. Each researcher costs
one Claude call per ranking; each discipline edit costs one more.

## Run locally

Requires Python 3.10+.

### Windows (PowerShell)

```powershell
cd E:\github\discipline_committee          # your clone
py -m venv .venv
.\.venv\Scripts\Activate.ps1
# if PowerShell refuses to run the script, once:
#   Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
pip install -r requirements.txt
Copy-Item .env.example .env
notepad .env                                  # set ANTHROPIC_API_KEY (and the other keys you use)
uvicorn app.main:app --port 8010
```

Open http://127.0.0.1:8010. Next time you only need the `cd`, `Activate.ps1` and `uvicorn` lines.
To update: `git pull`, then `pip install -r requirements.txt` again if it changed.

### Linux / macOS (bash)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
# optional, better similarity (downloads ~100 MB of PyTorch + model):
# pip install -r requirements-embeddings.txt
cp .env.example .env
# edit .env and set ANTHROPIC_API_KEY (get one at https://console.anthropic.com)
uvicorn app.main:app --port 8010
```

Open http://127.0.0.1:8010 (any free port works).

To run it on a server for other people, see [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

An OpenAlex key is optional; a free one (https://openalex.org) raises the daily budget tenfold.

## Tests

```bash
pip install -r requirements-dev.txt          # same on Windows, inside the activated venv
python -m pytest -q
```

The tests fake both OpenAlex and Claude, so they need no network or key.

## Notes and open choices

- **Models**: chosen per task to save cost. Opus 5.5 (`CLAUDE_MODEL`) for decomposition, the review of selected scorings and Greek texts; Sonnet 5.5 (`CLAUDE_MODEL_MID`) for first-pass scoring, formal-title matches and baseline notes; Haiku 5.5 (`CLAUDE_MODEL_FAST`) for name spellings, paper classification and screening. `scripts/compare_judges.py` compares the set-ups on real researchers. Override any task with `MODEL_<TASK>` in `.env` (see spec §7.10).
  If Claude declines a request, the API's server-side fallback retries it on another model.
- **Google Scholar** has no public API, so Scholar profiles cannot be used directly; ORCID iDs work.
- The similarity-to-percent calibration (`CALIBRATION` in `app/embeddings.py`) is a first guess and
  should be tuned on a few researchers whose fit the committee already knows.
- Ranking runs execute inside the server process: run uvicorn with a single worker. A restart
  marks unfinished runs as interrupted.
- Secrets live only in `.env`, which is git-ignored. The SQLite cache in `data/` is also git-ignored.

## Full specification

See [docs/SPECIFICATION.md](docs/SPECIFICATION.md) for the architecture, API, data model, scoring details and open items.

## Layout

```
app/openalex.py    author search, paper fetch, researcher discovery
app/db.py          SQLite (disciplines, pool, papers, embeddings, runs, results)
app/embeddings.py  similarity (sentence-transformers or TF-IDF)
app/llm.py         Claude: field decomposition and match judgment
app/service.py     pool, disciplines, scoring and background ranking runs
app/main.py        FastAPI routes
app/static/        the web page
```
