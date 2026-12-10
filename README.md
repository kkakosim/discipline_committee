# Researcher-to-discipline matcher

A small web app for a discipline committee: it ranks researchers by how well their publications
match a scientific discipline.

## How it works

- **Disciplines.** Save a discipline as a title and description; edit it any time. Claude breaks the
  text into 3-8 weighted subareas (re-generated only after an edit), or you **Edit subareas** by
  hand: name, description, keywords and importance % (with a sum and **Rebalance to 100%**), with a
  cheap-model **Suggest** for the description and keywords and a **Check overlaps and coverage**.
- **Researcher pool.** Add researchers by name, ORCID iD or OpenAlex author ID. Names are ambiguous,
  so the app lists candidates (institution, ORCID, paper count, topics) and you pick. Their papers
  (title, abstract, keywords, topics) come from [OpenAlex](https://openalex.org) and are cached in
  SQLite, re-fetched when older than `CACHE_MAX_AGE_DAYS` (default 30).
- **Import from Excel.** Upload a register (e.g. the external electors list) on the pool page, or
  straight into a discipline (its researchers join the discipline's shortlist, optionally marked
  Internal or External). Greek names are turned
  into likely English spellings, each row gets a short list of OpenAlex candidates (affiliation,
  topics, top papers), and you pick, skip or search by hand before anything is added.
- **Find researchers.** For a discipline, OpenAlex suggests authors with the most recent papers
  matching its subareas; add the ones you want to the pool.
- **Baseline.** In a finished ranking, pick one researcher as the baseline: everyone scoring at or
  above them gets a justification of why they are equally or more relevant, without naming them.
- **Legal criteria.** The committee's rules for same-subject electors live in
  `rules/elector_rules.md` (path set by `ELECTOR_RULES_PATH`). Each researcher is internal or
  external per discipline; the tool checks identity of the APELLA subject with the discipline title,
  the share of work in the discipline (≥50% for internal electors) and, for external ones, same
  scientific field plus an extensive record, and says on the badge which test passed or failed,
  with the numbers. Per discipline you set: when a subject counts as identical (word for word; or
  translated; or near-identical wording), and which papers count (core only, or core + adjacent).
  For externals, a broader subject that contains the discipline (e.g. Chemical Engineering) counts as
  the same field: the AI proposes these **grey-zone subjects** during ranking and the committee
  confirms or rejects each on the discipline page; a per-researcher override with a justification
  covers the rest.
- **Access.** Viewing is public; set `ADMIN_PASSWORD` in `.env` so that adding or changing anything
  (and every call that costs API credit) needs **Sign in to edit**. Required on a server.
- **Three criteria.** Per discipline, each researcher gets a formal-title score (APELLA subject vs the
  discipline; identical = 100), the subarea analysis and the article share, plus a combined score
  whose balance is set per discipline with a triangle control (default 50/30/20 in `.env`). The
  subarea criterion weighs a few very strong subareas above the plain average (best K subareas,
  share set per discipline); the article share counts core papers plus adjacent ones at a weight set
  per discipline (default 0). Changing these re-computes the ranking without new AI calls.
  Internal / External and Expert are set per discipline.
- **Filter and sort.** Researcher lists filter as you type (names and affiliations, Greek or Latin,
  accents ignored) and sort by surname; the listing has an "Experts only" filter.
- **Subject matter experts.** Per discipline, tick **Expert** on researchers in the listing. Each gets a Greek justification in the committee template's structure (paper counts, share
  in the discipline, citations, 5 indicative publications). **Review Experts' Justification** shows the
  whole document on the page, where signed-in users correct the texts and can print or save it as PDF;
  **Download Experts' Justification** gives the same document as an editable Word file. Every researcher can carry their formal APELLA subject.
- **Screen a large pool.** Before ranking, **Screen pool** compares every researcher's stored papers with
  the discipline (free) and rates short profiles of those who pass with the cheapest model (cents for
  hundreds). You tick and confirm a shortlist; rankings and re-scoring then cover only it.
- **Tiered scoring.** Sonnet scores everyone; Opus checks the top of the ranking and borderline cases
  ("checked twice"). **Overnight (half price)** sends a ranking through the Batch API.
- **Rank.** Score the shortlist, the researchers of the latest ranking, or selected researchers
  against a discipline (the section is folded until you need it). Runs work in the background with
  a progress bar; every run is kept in the discipline's history. A researcher already scored against
  the same discipline text, subareas and papers is not re-scored (no extra Claude cost) unless you
  tick "Re-score all". In a ranking you can **Retry** the researchers that failed, **add** selected
  researchers to it, **merge** another ranking into it, or **delete** rankings (paid-for scores are
  kept and reused). Researchers with very many papers are handled: paper classification falls back
  to a stronger model and leaves papers it cannot classify out of the shares.
- **Settings page.** Signed in, **Settings** changes most `.env` values (models, defaults, colours,
  screening, legal) without editing the file; secrets stay in `.env`. The app opens on the
  **Researcher pool** page.

### Scoring

For each subarea:

- *Similarity score*: text similarity between the subarea and each paper (sentence-transformers if
  installed, otherwise built-in TF-IDF); the mean of the 5 closest papers, mapped to 0-100.
- *Claude score*: Claude reads the 8 most similar papers per subarea plus a profile of the whole
  record and scores 0-100 with a short justification citing papers.
- *Combined* = `AI_WEIGHT` x Claude + (1 - `AI_WEIGHT`) x similarity (default 0.6 / 0.4).

The subarea mean is the subarea scores weighted by subarea importance; the subarea criterion blends
it with the best subareas (see above). Each researcher costs one judge call (Sonnet) plus cheap paper
classification per ranking; Opus reviews only the top and borderline cases. Measured cost: about
$0.05 per researcher, half with the overnight option.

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

To run it on a server for other people, see [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) (systemd +
nginx + certbot; `scripts/deploy-update.sh` updates the server and rolls back if needed).

An OpenAlex key is optional; a free one (https://openalex.org) raises the daily budget tenfold.

## Tests

```bash
pip install -r requirements-dev.txt          # same on Windows, inside the activated venv
python -m pytest -q
```

The tests fake both OpenAlex and Claude, so they need no network or key.

## Notes and open choices

- **Models**: chosen per task to save cost. Opus 5.5 (`CLAUDE_MODEL`) for decomposition, the review of selected scorings and Greek texts; Sonnet 5.5 (`CLAUDE_MODEL_MID`) for first-pass scoring, formal-title matches and baseline notes; Haiku 5.5 (`CLAUDE_MODEL_FAST`) for name spellings, paper classification, screening and the subarea helpers. `scripts/compare_judges.py` compares the set-ups on real researchers. Override any task with `MODEL_<TASK>` in `.env` (see spec §7.10).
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
app/llm.py         Claude: decomposition, judging, review, classification, formal match, helpers, batches
app/service.py     pool, disciplines, scoring, legal inputs and background ranking runs
app/screening.py   pool screening and the shortlist
app/legal.py       legal paths for same-subject electors
app/experts.py     subject matter experts: Greek texts and Word export
app/importer.py    Excel register import
app/settings_admin.py  the Settings page (overrides of .env)
app/main.py        FastAPI routes
app/static/        the web page
scripts/           deploy-update.sh (server update/rollback), compare_judges.py (model comparison)
```
