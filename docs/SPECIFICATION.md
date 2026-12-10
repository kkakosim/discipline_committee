# Researcher-to-discipline matcher: specification and handoff

> **Keep this document current.** It is the reference for anyone, person or agent, who picks up
> this project. Amend it in the same commit as any change to behaviour, settings, API, data model
> or scoring, and record new decisions in §2 and resolved or new issues in §10.

This document describes what the tool does, how it is built, and what is still open, so that
another developer or agent can continue the work. It describes the code as of branch
`claude/project-thread-uypgk5` (PR #1). When code and this document disagree, the code wins:
please update this file in the same change.

---

## 1. Purpose

A discipline committee needs to know how well researchers' published work matches a scientific
discipline (for example, to check committee composition or screen candidates). The tool:

1. stores **disciplines** (title + free-text description), editable over time;
2. keeps a **researcher pool**: researchers identified unambiguously in OpenAlex;
3. collects each researcher's papers (title, abstract, keywords, topics) and **caches** them locally;
4. has Claude **decompose** a discipline into weighted subareas;
5. **ranks** the pool (or a chosen subset) against a discipline with a percentage per researcher,
   per-subarea scores and a short written justification that cites papers;
6. optionally takes one ranked researcher as a **baseline**: everyone scoring at or above the
   baseline gets an extra justification of why they are equally or more relevant to the discipline,
   written without mentioning the baseline researcher;
7. keeps, per discipline, a list of **subject matter experts** («Τουλάχιστον 50% του συνολικού
   έργου στο γνωστικό αντικείμενο»), marked by hand, each with a **Greek justification** in the
   committee template's structure, and exports the list as a **Word document**;
8. **imports researchers in bulk** from an Excel register (the external electors list format):
   each row gets a short list of OpenAlex candidates and the user decides who is added, into the
   pool or straight into a discipline's shortlist;
9. **screens a large pool** cheaply into a per-discipline shortlist that the user confirms, so the
   expensive scoring runs only on plausible researchers (§7.17);
10. gives every ranked researcher **three criteria** (formal APELLA title, subarea analysis, article
    share) and a **legal path** for same-subject electors with the reason in numbers (§7.11, §7.14);
11. lets the committee tune each discipline: subareas by hand, identity rule, papers counted for
    the legal test, grey-zone APELLA subjects and per-researcher overrides (§7.11, §7.19).

Target deployment: run locally for testing, then on an Ubuntu server for a small group of users
(transp06, behind nginx at `matcher.synathena.io`; see §11).

## 2. Decisions made with the product owner

| Topic | Decision |
|---|---|
| Paper source | OpenAlex (free, ORCID-linked). Google Scholar has no public API and is not supported. |
| Fetch strategy | Bulk list queries per author (200 papers/request, about $0.0001 per request). Per-DOI lookups via ORCID were considered and rejected: about 200x more requests. |
| Name disambiguation | The app shows candidate profiles (institution, ORCID, works count, topics) and the user picks one. ORCID iD and OpenAlex ID inputs resolve directly. |
| Score method | Both AI judgment and text similarity, blended per subarea (default 60% AI / 40% similarity). |
| "All researchers" | Means the saved researcher pool, not all of OpenAlex. The **Find researchers** feature suggests OpenAlex authors to add. A run can be limited to selected researchers. |
| Disciplines | Saved with a title and description; editable; subareas are regenerated after an edit. |
| LLM | Claude, model chosen per task (§7.10): Opus 5.5 where quality matters, Sonnet 5.5 for baseline notes, Haiku 5.5 for light tasks. |
| Legal criteria | The committee's rules for same-subject electors (internal / external, literal identity of the APELLA subject, ≥50% exception, same scientific field) are stored in a file and applied as in §7.11. |
| Subject matter experts | Marked manually per discipline, with a tick in the researcher listing. For each, Claude counts the papers inside the discipline (from titles, venues, keywords) and writes a Greek-only justification following the committee's sample document (structure and style only; the sample was for another discipline). Bibliometrics come from OpenAlex, not Scopus. |
| APELLA field | Every researcher has an optional free-text field with the formal subject of their discipline as listed in the APELLA system; the Greek justification uses it where the template states the researcher's subject. |
| Bulk import | Excel upload in the format of the register of external electors. Google Scholar has no API, so candidates come from OpenAlex: Claude proposes likely English spellings of Greek names (ELOT 743 transliteration as fallback) and the English institution name; candidates are ranked by name and institution and shown with affiliations, topics and top papers. The user picks one per row, skips it, or searches by hand; nothing is added without confirmation. |
| Model tiers (2026-12-09) | Cost per task: Haiku 5.5 for spelling, paper classification, screening and subarea helpers; Sonnet 5.5 for the first-pass judge, formal-title checks and baseline notes; Opus 5.5 for decomposition, the review of selected scorings and Greek texts (§7.10, §7.16). Overnight half-price batches are an option per ranking. |
| Screening (2026-12-09) | A pool above `SCREEN_REQUIRED_ABOVE` is screened before ranking (free similarity + formal title, then Haiku on profiles); the user confirms a per-discipline shortlist; rankings and **Re-score all** cover only the shortlist (§7.17). |
| Three criteria | The formal APELLA subject is the primary criterion; formal title, subarea analysis and article share are scored separately and combined with a per-discipline balance (triangle control; default 0.5 / 0.3 / 0.2). Subareas use a peak formula so one or two very strong subareas count (§7.14). Article share counts core papers by default (adjacent weight 0, set per discipline). |
| Subareas by hand (2026-12-09) | Optional per discipline, with importance weights (equal by default), a cheap helper that suggests descriptions and keywords, a sum with **Rebalance to 100%**, and an overlap and coverage check (§7.19). |
| Identity rule (2026-12-09) | Per discipline: literal (default), the same title translated, or near-identical wording (§7.11). |
| Externals with a general subject (2026-12-09) | A broader APELLA subject that contains the discipline (e.g. "Chemical Engineering") counts as the same scientific field; grey-zone subjects are asked of the AI once per discipline during ranking and confirmed or rejected by the committee; a per-researcher override with a required note covers the rest (§7.11). Nothing is hard-coded per subject. |
| Legal paper basis (2026-12-09) | Per discipline: `core` or `broad` (core + adjacent) papers count for the 50% test and the extensive record; `.env` default broad, experimental disciplines should use core. |
| Rankings (2026-12-09) | One list per ranking: failed researchers are retried in place, more researchers can be added to the ranking shown, rankings can be merged, and deleting a ranking keeps its scores for reuse (§7.20). |
| Access (2026-12-09) | Viewing is public; changes and paid calls need `ADMIN_PASSWORD` sign-in (§7.13). Colours: red < 35, orange < 70, green ≥ 70. The researcher pool is the landing page. |
| Baseline researcher | The user picks one researcher in a finished ranking. The threshold is that researcher's overall %; every other researcher at or above it gets a relevance justification that must not name or refer to the baseline. (Interpretation of the owner's request "select one of the authors as the basis, i.e. >50% similarity".) |

## 3. Architecture

```
Browser (app/static/index.html, vanilla JS)
   │  JSON over HTTP
   ▼
FastAPI (app/main.py) ── routes, validation, error mapping
   │
   ▼
service.py ── pool, disciplines, scoring pipeline, background ranking runs
   │            │                │                 │
   ▼            ▼                ▼                 ▼
openalex.py   llm.py          embeddings.py      db.py (SQLite)
(HTTP API)    (Claude API)    (TF-IDF or         disciplines, authors, works,
                               sentence-          embeddings, runs, results
                               transformers)
```

Single process, single uvicorn worker. Ranking runs execute in background threads inside the
server process (see §7.4).

### 3.1 Files

| Path | Role |
|---|---|
| `app/config.py` | Reads settings from environment / `.env` (§5). Frozen `Settings` dataclass, module-level `settings`. |
| `app/openalex.py` | OpenAlex client: author search, author profile, paper fetch with paging, abstract reconstruction, researcher discovery. Retries 429s; wraps all HTTP failures in `OpenAlexError`. |
| `app/db.py` | SQLite schema, migrations and all queries. WAL mode; one short-lived connection per call. |
| `app/embeddings.py` | Subarea-to-paper similarity: sentence-transformers if installed, else built-in TF-IDF. Cosine to percent calibration. |
| `app/llm.py` | Claude calls with structured output (decomposition, judge, review, formal title, title identity, parent subject, paper classification with fallbacks, screening, subarea helpers, Greek texts). Pydantic schemas. Raises `LLMError` (`CutOff`, `Declined`). |
| `app/screening.py` | Pool screening into a per-discipline shortlist (§7.17). |
| `app/settings_admin.py` | Settings page: overrides of `.env` stored in `app_settings` (§7.18). |
| `app/auth.py` | Password sign-in for changes (§7.13). |
| `app/legal.py` | Legal path for same-subject electors (§7.11). |
| `rules/elector_rules.md` | The legal criteria text (Greek), configurable with `ELECTOR_RULES_PATH`. |
| `app/experts.py` | Subject matter experts: paper classification, statistics, Greek justification, reference formatting, Word export. |
| `app/importer.py` | Excel register parsing, Greek-to-Latin name variants, candidate search and ranking, background matching and adding. |
| `app/service.py` | Business logic: cache-aware paper loading, pool, discipline keys and decomposition cache, scoring, ranking runs, discovery. |
| `app/main.py` | FastAPI routes (§6), lifespan hook that marks interrupted runs. |
| `app/static/index.html` | Whole UI: HTML, CSS and JS in one file, no build step. |
| `tests/test_pipeline.py`, `tests/conftest.py` | Offline tests; OpenAlex and Claude are faked; `conftest.py` makes tests ignore `.env` (§9). |
| `scripts/deploy-update.sh` | Server update with database backup, health check and automatic code rollback; `--rollback [--restore-db]` (§11, DEPLOYMENT.md §7). |
| `scripts/compare_judges.py` | Live cost and score comparison of Sonnet, Opus and Sonnet + Opus review (spends money). |
| `docs/DEPLOYMENT.md` | Ubuntu server guide (systemd, nginx, certbot, updates, backups). |
| `requirements*.txt` | Runtime, optional embeddings, dev/test dependencies. |
| `.env.example` | Template for `.env` (never commit `.env`). |

## 4. Setup

Python 3.10+.

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
# optional semantic similarity (PyTorch + model download):
# pip install -r requirements-embeddings.txt
cp .env.example .env               # then fill in the keys
uvicorn app.main:app --port 8010   # one worker only
python -m pytest -q                # offline tests
```

Open `http://127.0.0.1:8010`. (On the owner's Windows PC port 8000 is taken by another app.)

## 5. Configuration (environment variables)

All are read once at start-up from the environment or `.env` (grouped in `.env.example` by section).
Every non-secret one can be changed on the Settings page (§7.18), which overrides `.env`.

| Variable | Default | Meaning |
|---|---|---|
| `ANTHROPIC_API_KEY` | (none) | Claude API key. Required for decomposition and scoring. |
| `ANTHROPIC_WORKSPACE_ID` | (none) | Needed only when the key is not scoped to a workspace; sent as the `anthropic-workspace-id` header. |
| `CLAUDE_MODEL` | `claude-opus-5-5` | Strong tier: decomposition, the review of selected scorings, Greek texts. |
| `CLAUDE_MODEL_MID` | `claude-sonnet-5-5` | Mid tier: first-pass scoring (judge), formal-title match, baseline justifications. |
| `CLAUDE_MODEL_FAST` | `claude-haiku-5-5` | Cheap tier: Latin spellings of Greek names, paper-in-field classification, screening profiles, subarea helpers. |
| `FORMAL_SAME_FIELD` | `60` | Formal-title match at or above this counts as "same scientific field" for the legal test. |
| `COLOR_RED_BELOW`, `COLOR_GREEN_FROM` | `35`, `70` | Score colours in the page: red below, orange between, green from. |
| `ARTICLE_ADJACENT_WEIGHT` | `0` (core only, Kosta 2026-12-09) | Default weight of adjacent papers in the article-share criterion: (core + w × adjacent) / all papers. Set per discipline in the UI. Independent of `LEGAL_SHARE_BASIS`. |
| `SUBAREA_PEAK_K`, `SUBAREA_PEAK_SHARE` | `2`, `0.7` | Default subarea aggregation (§7.14): share × mean of the best K subareas + (1 − share) × weighted mean, never below the weighted mean; K is capped at all-but-one subarea. Per discipline in the UI. |
| `REVIEW_MODE` | `selected` | Tiered scoring (§7.16): `selected` (top of the ranking, borderline scores, decisive same-field verdicts), `all`, or `off` (single tier). Opus only: `MODEL_JUDGE=claude-opus-5-5` and `REVIEW_MODE=off`. |
| `REVIEW_TOP_N`, `REVIEW_THRESHOLD`, `REVIEW_BAND` | `5`, `50`, `10` | The review covers the top N by combined score and subarea scores within BAND points of THRESHOLD. |
| `SCREEN_MIN_SIMILARITY`, `SCREEN_MIN_FORMAL`, `SCREEN_MIN_KEEP` | `40`, `60`, `10` | Screening stage 0 (§7.17): pass with paper similarity ≥ the first or formal-title match ≥ the second; at least MIN_KEEP pass. |
| `SCREEN_AI`, `SCREEN_AI_MIN` | `on`, `40` | Screening stage 1 (cheap model on profiles) and the rating needed to be suggested. |
| `SCREEN_REQUIRED_ABOVE` | `40` | A pool larger than this cannot be ranked as a whole: screen it and confirm a shortlist, or select researchers. |
| `ELECTOR_RULES_PATH` | `rules/elector_rules.md` | Legal criteria for same-subject electors (Greek text, `<!-- -->` comments stripped), sent to Claude for judging and Greek texts (§7.11). Editing it changes the discipline key, so rankings re-score. |
| `LEGAL_SHARE_BASIS` | `broad` (Kosta's choice, 2026-12-09) | Default papers counted for the 50% share and the extensive record: `core` (strict) or `broad` (core + adjacent). Each discipline can set its own on the page (`PUT .../legal_basis`), which is recomputed without AI calls. Part of the discipline key. |
| `IDENTITY_MODE` | `literal` | Default identity rule for disciplines without their own: `literal`, `translation` or `near` (§7.11). |
| `EXTENSIVE_MIN_PAPERS` | `10` | In-field papers that count as an "extensive published record" for the external path (a guess; the law gives no number). |
| `WEIGHT_FORMAL`, `WEIGHT_SUBAREAS`, `WEIGHT_ARTICLES` | `0.5`, `0.3`, `0.2` | Default balance of the combined score for disciplines whose balance was never set (normalized to sum 1). |
| `MODEL_FORMAL` | empty | Override for the formal-subject match (default Sonnet 5.5). |
| `ADMIN_PASSWORD` | empty | Password for changes (§7.13). Empty: everything open (local use only). |
| `MODEL_<TASK>` | empty | Per-task override, e.g. `MODEL_CLASSIFY=claude-opus-5-5`. Tasks: DECOMPOSE, SCREEN, JUDGE, REVIEW, FORMAL, BASELINE, CLASSIFY, GREEK_SUMMARY, GREEK_EXPERT, SPELLING, SUGGEST. |
| `OPENALEX_API_KEY` | (none) | Optional. Raises the daily OpenAlex budget 10x and enables cursor paging. Sent as `Authorization: Bearer`. |
| `DB_PATH` | `data/cache.sqlite3` | SQLite file (directory is created). |
| `CACHE_MAX_AGE_DAYS` | `30` | Papers older than this are re-fetched on next use. |
| `MAX_WORKS_PER_AUTHOR` | `1000` | Cap on papers fetched per researcher (newest first). |
| `EMBEDDING_MODEL` | `sentence-transformers/all-MiniLM-L6-v2` | Used only if sentence-transformers is installed. |
| `AI_WEIGHT` | `0.6` | Share of the Claude score in each subarea score (0..1). |

Secrets live only in `.env`, which is git-ignored, as is `data/`. The repository is public.

## 6. HTTP API

All bodies are JSON. Errors: `404` not found, `422` validation, `502` OpenAlex or Claude failure
(`detail` has a readable message).

| Method and path | Body / query | Returns |
|---|---|---|
| `GET /` | | The UI. |
| `POST /api/login` / `POST /api/logout` | `{password}` / – | Sign in / out for changes (§7.13). |
| `GET /api/status` | | `auth_required`, `can_edit`, model per task, whether keys are configured, `ai_weight`, `colors`, and `busy {rankings, baselines, expert_texts, imports, screenings, any}`: work a restart would interrupt (overnight batch rankings resume by themselves and are not counted). Used by `scripts/deploy-update.sh`. |
| `GET /api/disciplines` | | `{results: [discipline]}`, newest edit first. |
| `POST /api/disciplines` | `{title (2-200), description (20-8000)}` | The created discipline. |
| `GET /api/disciplines/{id}` | | Discipline plus `key`, `decomposition_current`, `runs` (last 10). |
| `PUT /api/disciplines/{id}` | same as POST | The updated discipline. |
| `DELETE /api/disciplines/{id}` | | Deletes it with its runs and results. |
| `POST /api/disciplines/{id}/analyze` | | Generates (or returns cached) subareas. |
| `GET /api/disciplines/{id}/discover` | `since_years` (1-50, default 10), `limit` (1-50, default 25) | Suggested OpenAlex authors with `matching_papers`, `in_pool`. |
| `POST /api/disciplines/{id}/runs` | `{author_ids?: ["A..."], refetch_papers?, rescore?, batch?: bool}` | `{run_id}`. Empty or missing `author_ids`: the confirmed shortlist, else the whole pool if it has at most `SCREEN_REQUIRED_ABOVE` researchers (else 404 asking for a screening). `batch`: overnight half-price run (§7.16). |
| `POST /api/disciplines/{id}/runs/estimate` | same as a run | Counts and rough cost, with `reviews`, `review_usd`, `judge_model`, `review_model`, `per_researcher {opus_only, sonnet_only, review_one, rest}`. |
| `GET /api/settings` | | Sections of settings with value, `.env` value, source (default / env / page), type and limits, plus `secrets [{env, set}]` (never values). Needs sign-in. |
| `PUT /api/settings` | `{values: {ENV: value \| null}}` | Changes non-secret settings (null = back to `.env`); 422 for secrets, read-only or invalid values. |
| `GET /api/disciplines/{id}/screen` | | Latest screening (`rows`, `counts`, `shortlist`, `screened_at`, `current`), `pool`, `not_screened`, `running`, `estimate`. |
| `POST /api/disciplines/{id}/screen` | | Starts a screening in the background (§7.17). |
| `PUT /api/disciplines/{id}/shortlist` | `{author_ids: [...] \| null}` | Confirms the shortlist (null drops it). |
| `POST /api/disciplines/{id}/shortlist/change` | `{add: [...], remove: [...]}` | Adds pool researchers to the shortlist (creating it) or removes them; no screening needed. |
| `GET /api/runs/{run_id}` | | Status, `total`, `done`, `ranking` (sorted by overall %, errors last), `pending`, `baseline` (or null). With a baseline, ranking entries carry `is_baseline`, `above_baseline`, and when written `baseline_justification` or `baseline_error`. |
| `POST /api/runs/{run_id}/baseline` | `{author_id: "A..." \| null}` | Sets the baseline (starts writing justifications in the background) or clears it with `null`. 404 if the run is unfinished or the researcher has no score in it. |
| `PUT /api/disciplines/{did}/subareas` | `{subareas: [{name, description, weight, keywords}] \| null}` | Subareas entered by hand (at most 15, unique names; weights relative, all 0 = equal) replace Claude's decomposition and become part of the discipline key, so the next ranking scores everyone again. `null` goes back to Claude's subareas. |
| `PUT /api/disciplines/{did}/identity_mode` | `{mode: "literal" \| "translation" \| "near" \| null}` | When an APELLA subject counts as identical to the title (legal path 1): word for word; or also the same title translated (Claude checks subjects with formal score ≥ 85); or also near-identical wording (formal score ≥ 85). `null` = IDENTITY_MODE from .env (default literal). Setting a non-literal rule checks the pool's near-identical subjects in the background. |
| `POST /api/disciplines/{did}/subareas/suggest` | `{name, description, keywords, others}` | Cheap model (task `suggest`, Haiku tier) proposes a description and 5-8 keywords for one subarea from partial input. |
| `POST /api/disciplines/{did}/subareas/check` | `{subareas}` | Cheap model lists overlapping subareas and topics of the description no subarea covers. |
| `PUT /api/disciplines/{did}/authors/{aid}/same_field` | `{value: true \| false \| null, note}` | Committee override of "same scientific field" for this researcher in this discipline (note required, shown in the legal reason); `null` removes it. Otherwise same field = formal score ≥ FORMAL_SAME_FIELD, or the APELLA subject is a broader subject that contains the discipline (e.g. Chemical Engineering; asked of the formal model for subjects below the threshold; Kosta, 2026-12-09), or, without an APELLA subject, the judge's reading of the work. |
| `PUT /api/disciplines/{did}/legal_basis` | `{basis: "core" \| "broad" \| null}` | Papers counted for the legal 50% test and the extensive record in this discipline (null: LEGAL_SHARE_BASIS). Recomputed from stored core/adjacent counts, no new AI calls; expert texts written under the other basis show as outdated. |
| `GET/PUT /api/disciplines/{did}/subjects` | PUT `{apella_norm, decision: true \| false \| null}` | Grey-zone APELLA subjects of the pool (formal 30–59): the AI's answer to "does it contain the discipline?" (asked once per subject per discipline during ranking, kept across text edits) and the committee's ruling, which overrides it for everyone with that subject. |
| `POST /api/runs/{run_id}/retry` | – | Scores again, inside the same ranking, the researchers that failed or were never scored. 404 if nothing is missing, the run is still running, or the discipline text changed since. |
| `POST /api/runs/{run_id}/merge` | `{other_run}` | Moves the other ranking's results into this one (its rows replace this ranking's rows for the same researchers) and deletes it. Both must be finished and use the same discipline text. |
| `POST /api/disciplines/{did}/runs` with `into_run` | `{author_ids, into_run}` | Scores the selected researchers into an existing ranking instead of starting a new one. |
| `DELETE /api/runs/{run_id}` | – | Deletes a finished ranking. Its successful scores stay (detached from the ranking) and are reused by later rankings while the discipline key is unchanged. |
| `GET /api/runs/{run_id}/export.xlsx` | | Excel export of the ranking (§7.15). |
| `PUT /api/disciplines/{did}/subarea_aggregation` | `{peak_k, peak_share, adjacent_weight}` or no body | Subarea peak formula and adjacent weight (§7.14); no body resets to `.env`. |
| `POST /api/disciplines/{did}/experts/generate` | | Queues the Greek texts of all experts that have none or an outdated one. |
| `GET /api/authors/search?q=&institution=` | name in Greek or Latin script (either order), ORCID iD or OpenAlex ID (min 3 chars); optional institution | `{variants, institution_en, results}`: up to 5 candidates scored like the import (§7.8.1), with `match_score`, `institution_match`, `suggested`, `top_works`, `in_pool`. |
| `GET /api/pool` | | Pool members with `cached_papers`, `works_fetched_at`. |
| `POST /api/pool` | `{author_id: "A..."}` | Fetches profile and papers, adds to pool. |
| `DELETE /api/pool/{author_id}` | | Removes from pool (cached papers stay). |
| `PUT /api/disciplines/{did}/authors/{author_id}/elector_type` | `{elector_type: "internal" \| "external" \| null}` | Per discipline. Internal = member of the department; external = anyone else. |
| `PUT /api/disciplines/{did}/weights` | `{formal, subareas, articles}` or no body | Stores the combined-score balance (normalized to sum 1); no body resets to the `.env` default. |
| `PUT /api/authors/{author_id}/apella` | `{apella_field: str \| null}` | Sets the researcher's APELLA subject (max 500 chars). |
| `GET /api/disciplines/{id}/experts` | | `{results: [expert]}` (§7.7). |
| `POST /api/imports?filename=&discipline_id=&elector_type=` | raw .xlsx bytes (max 10 MB) | `{import_id}`; parsing is immediate, matching runs in the background. With `discipline_id`, everyone added joins that discipline's shortlist (and gets `elector_type` there if given and unset). |
| `GET /api/imports` | | Recent imports with row and added counts. |
| `GET /api/imports/{id}` | | Import with `rows[] {row_no, data, status, variants, institution_en, candidates[], chosen_author_id, error}`; candidates carry `match_score`, `suggested`, `top_works`, `in_pool`. |
| `POST /api/imports/{id}/rows/{row_no}/search` | `{q}` | Replaces the row's candidates with a manual search (name, ORCID or OpenAlex ID). |
| `POST /api/imports/{id}/add` | `{choices: {"<row_no>": "A..." \| null}, expert_discipline_id?}` | Adds chosen researchers (null skips the row) in the background. |
| `DELETE /api/imports/{id}` | | Deletes the import (added researchers stay). |
| `POST /api/disciplines/{id}/experts` | `{author_id}` | Marks a researcher as expert (adds to pool if unknown) and starts generation in the background. |
| `POST /api/disciplines/{id}/experts/{author_id}/regenerate` | | Recomputes statistics and rewrites the text (discards hand edits). |
| `PUT /api/disciplines/{id}/experts/{author_id}` | `{heading_name?, heading_institution?, justification?}` | Saves hand edits; sets `edited`. |
| `DELETE /api/disciplines/{id}/experts/{author_id}` | | Unmarks. |
| `GET /api/disciplines/{id}/experts/export.docx` | | Word document of all finished experts ("Download Experts' Justification"; file `experts-justification-discipline-{id}.docx`). |
| `GET /api/disciplines/{id}/experts/document` | | The same content as JSON (`title`, `discipline_title`, `summary_bullets`, `intro`, `experts[] {number, author_id, name, institution, heading, justification, edited, indicative[] {reference, doi}}`) for **Review Experts' Justification**: the page shows it as a document, signed-in users correct each text in place (saved with `PUT .../experts/{author_id}`, so the download follows), and **Print / PDF** prints only the document. Public, like the download. |

Discipline object: `id, title, description, decomposition (FieldDecomposition or null),
decomposition_key, created_at, updated_at` (timestamps are Unix seconds).

## 7. Core logic

### 7.1 Researcher lookup and papers (`openalex.py`, `service.load_author_works`)

- `search_authors(q)`: an ORCID pattern goes to `/authors/orcid:<id>`; `A\d+` goes to
  `/authors/<id>`; otherwise `/authors?search=<q>&per-page=10`. Profiles are summarized to
  `id, name, orcid, works_count, cited_by_count, institutions, top_topics, alternative_names`.
- `fetch_works(author_id)`: `/works?filter=author.id:<id>&per-page=200&sort=publication_year:desc`
  with selected fields. Uses cursor paging when an OpenAlex key is set, page numbers otherwise.
  Works without a title are skipped. Abstracts are rebuilt from OpenAlex's inverted index.
  Normalized work: `id, doi, title, year, cited_by_count, type, venue, abstract, keywords, topics,
  authors` (author display names in byline order, at most 40).
- Caching: `load_author_works` re-fetches when there is no cached copy, it is older than
  `CACHE_MAX_AGE_DAYS`, or `force_refresh`. If OpenAlex fails and a cached copy exists, the cache
  is used and the source is reported as `cache (refresh failed)`.
- Merged OpenAlex IDs redirect (followed); the profile is stored under the requested ID with the
  surviving ID in `canonical_id`.

### 7.2 Discipline decomposition (`llm.decompose_field`, `service.ensure_decomposition`)

- Input: `title + "\n\n" + description`, wrapped in `<field_description>` tags and treated as data.
- Output (`FieldDecomposition`): `field_name`, 3-8 `subareas` each with `name`, `description`,
  `weight`, `keywords`. Weights are clamped at 0 and normalized to sum to 1. Duplicate names get a
  suffix such as " (2)", because results are matched back by name.
- Cached in `disciplines.decomposition_json` under a **discipline key** (§7.5); regenerated when
  the key changes.

### 7.3 Scoring one researcher (`service.score_author`)

For each subarea *s* with weight *w_s*:

1. **Similarity.** Query text = `name. description keywords`. Paper text = title, abstract,
   keywords, topics. Cosine similarity to every paper; the mean of the top 5 is mapped to 0-100
   by linear calibration `(cos - lo) / (hi - lo)` clamped, with `(lo, hi)` = `(0.02, 0.30)` for
   TF-IDF and `(0.15, 0.65)` for neural models. These ranges are guesses (§10).
2. **Claude judgment.** One call per researcher (`llm.judge_match`) receives: researcher profile;
   a publication summary (paper count, papers with abstracts, year span, 15 most frequent primary
   topics, 30 most-cited titles); and per subarea the 8 most similar papers (title, year, venue,
   keywords, first 1200 characters of the abstract). It returns per subarea `score` 0-100 against
   a written rubric, a 2-3 sentence `justification`, and `evidence_work_ids`, plus an
   `overall_justification`.
3. **Combined** = `AI_WEIGHT * ai + (1 - AI_WEIGHT) * similarity`.

**Overall %** = Σ *w_s* × combined_s.

Judgments are matched to subareas by name (case-insensitive). If Claude reworded a name but
returned the same number of subareas in order, the positional entry is used; otherwise the
subarea gets 0 with a note.

Claude request settings: `client.beta.messages.parse` with a pydantic `output_format`,
`max_tokens=16000`, `output_config.effort="medium"`, and server-side refusal fallback
(`betas=["server-side-fallback-2026-07-01"]`, `fallbacks="default"`). Refusals, cut-off or
unparseable answers, auth, rate-limit, API and connection errors all become `LLMError`.

Since the legal criteria were added, scoring also (a) sends the researcher's APELLA subject and
the criteria text to the judge, which returns `same_scientific_field` and a one-sentence
`same_field_reason`, and (b) classifies all fetched papers with `llm.classify_in_field` (cheap
model) against the discipline title and description. Both are stored in the result as
`legal_inputs` (`in_field_publications`, `in_field_percent`, `same_scientific_field`,
`same_field_reason`, `apella_used`).

Classification is sent in chunks of 100 papers. If the cheap model declines a chunk or its answer is cut
off or empty (seen with some very prolific researchers), each model is asked twice: first the cheap
model, then the mid-tier (judge) model. If both fail, the chunk is split in two and tried again, down
to chunks of 10. Papers that still fail are recorded as `unclassified_publications` and left out of
the shares: `in_field_percent` and the article share use the classified papers as denominator. They
are never counted as outside, and the researcher is still scored. The page shows "N not classified".
In overnight batches, a failed chunk is redone directly with the same fallbacks.

### 7.4 Ranking runs (`service.start_run`, `_run`, `run_report`)

- `start_run` resolves the author list (given IDs or the whole pool), creates a `runs` row and
  starts a daemon thread.
- The thread sets status `analyzing discipline`, ensures the decomposition, then `running`, and
  scores researchers through a shared `ThreadPoolExecutor` (3 at a time). Each researcher's
  outcome (result or error message) is written to `results` as it finishes, so the UI shows
  partial rankings. Final status: `done`, or `failed` with `error` if the decomposition failed.
- On server start, runs not in a final state are marked `interrupted`.
- The UI polls `GET /api/runs/{id}` every 2.5 s while a run is active.
- Retry, add, merge and delete keep one list per ranking (§7.20).

### 7.5 Result reuse

The discipline key is `sha1(title, description, CLAUDE_MODEL, AI_WEIGHT, sha1 of the rules text,
LEGAL_SHARE_BASIS, and the hand-entered subareas when set)[:16]`. `CLAUDE_MODEL` (not the judge model)
stays in the key so that results made before tiering still match; each result records its own
models. A researcher is not re-scored (no Claude call) if a successful result exists with the same
key and the same paper set (`works_fingerprint`), unless **Re-score all** is set. Editing the
discipline text or its subareas, changing `CLAUDE_MODEL`, `AI_WEIGHT`, the rules or the default
legal basis therefore triggers re-scoring. The per-discipline balance, peak settings, adjacent
weight, identity rule, legal basis, grey-zone rulings and overrides do not: they are recomputed
from stored results.

### 7.6 Baseline researcher (`service.set_baseline`, `_write_baseline_notes`, `llm.relevance_justification`)

- Allowed only on a finished (or interrupted) run, for a researcher with a successful result.
  Stored on the run as `baseline_author_id` with `baseline_status` running / done / failed /
  interrupted.
- Threshold = baseline's `overall_percent`. Every other successful result with
  `overall_percent >= threshold` gets one Claude call (3 in parallel). Already written notes for
  the same run and baseline are reused.
- Claude receives: the field name and subareas; the "required standard" as anonymous numbers only
  (baseline overall % and per-subarea combined scores, no name, institution, papers or text); and
  the candidate's name, institutions, scores, per-subarea justifications and evidence titles. The
  prompt asks for 4-6 sentences on why the candidate is equally or more relevant, citing the
  candidate's own work, never naming or alluding to the reference researcher, and avoiding the
  words "baseline", "benchmark", "reference".
- Leak check: the output is searched (whole words, case-insensitive) for the baseline's name parts
  of 3+ letters from its display name and alternative names, except parts the candidate's own name
  shares, and for the banned words. On a hit Claude is asked once more; a second hit stores an
  error instead of the text.
- Notes are stored in `baseline_notes`; changing the baseline keeps old notes for that baseline.

### 7.7 Subject matter experts (`app/experts.py`)

Generation (`experts.generate`, background, 3 in parallel with other work):

1. Load the researcher's papers (cache rules of §7.1). Papers cached before author lists were
   stored (no `authors` key) are re-fetched once.
2. **Classification**: `llm.classify_in_field` sends papers in batches of 150 (id, title, venue,
   year, 5 keywords) with the discipline title and description, effort `low`, and gets a verdict per
   paper (title, venue, keywords and the first 400 characters of the abstract, batches of 100):
   `core`, `adjacent` or `outside`. Core + adjacent count (`LEGAL_SHARE_BASIS=broad`, the default);
   `core` counts only core papers; both counts are stored (`core_publications`, `adjacent_publications`). The prompt is deliberately strict
   (judge against the description, not the broad branch; when unsure, `adjacent`), because the
   count drives the 50% legal test. An earlier yes/no prompt counted 89-100% of papers as in-field
   for researchers with a 30% match.
3. **Statistics** (`compute_stats`): `total_publications` (all fetched works), `since_year`,
   `articles_and_reviews` (OpenAlex types `article`, `review`), `total_citations`,
   `in_field_publications`, `in_field_percent` (= in-field / total, rounded), `in_field_citations`,
   plus `openalex_works_count` and `incomplete` when the fetch cap cut the list short.
4. **Greek discipline summary** (`greek_summary`, cached per discipline key): 2-4 summary bullets
   and the counting criterion phrase completing «Ως έργο εντός του γνωστικού αντικειμένου μετρήθηκαν
   οι δημοσιεύσεις που ...».
5. **Greek justification** (`llm.greek_expert_justification`): input is the discipline title and
   Greek summary, the researcher (name, alternative names, institutions, topics), the APELLA
   field, the statistics, and the 40 most-cited in-field papers. Output: `heading_name`
   («Επώνυμο Όνομα», Greek script for Greek/Cypriot names), `heading_institution` (Greek for Greek
   and Cypriot institutions), the paragraph, and 5 indicative paper ids. The prompt prescribes the
   template's structure: APELLA subject and whether it matches the discipline literally, the
   bibliometric sentence with the given numbers only (thousands with a dot), what the in-field
   work covers, and one of the template's closing sentences. It contains a style example with
   invented data (no real persons from the sample are stored in the repository).
6. **Indicative publications**: the 5 returned ids (topped up with the most cited in-field papers),
   sorted by year, formatted as `Surname I., Surname I., Title, Venue (Year)` (12 authors, then
   "et al.").

Legal path: before writing, `legal.determine` is run with the exact counts, the APELLA subject
and the elector type; the writer receives `legal.path` (`identity`, `internal_50`,
`external_candidate`, `not_met` or `type_missing`), the criteria text, and phrases the paragraph
and its closing sentence for that path. It also returns `same_scientific_field`, stored in the
stats with `apella_used`. A justification is always written for a marked expert, even when the
criteria are not met (the path badge then says so).

Marking happens in the discipline's researcher listing (an **Expert** tick on each row, next to
the Internal / External selector). Ticking does **not** call Claude: the record is `pending`. One
**Generate texts (N pending)** button (`POST /api/disciplines/{did}/experts/generate`) queues all
experts that need a text: pending, failed, or *outdated* (the stored `inputs_key`, a hash of the
discipline key, APELLA subject, elector type and counting basis, differs from the current one) and
not edited by hand. Hand-edited outdated texts are flagged and kept until **Regenerate**; the
expert's Greek text, statistics, APELLA field and legal path show in that row's details. Marked
experts that are not in the selected ranking are listed after it ("not scored in this ranking").

Records live in `discipline_experts` with status queued / running / done / error. Hand edits are
kept until **Regenerate**. A server restart turns queued or running records into errors.

Word export (`export_docx`): heading «Αιτιολόγηση ένταξης εξωτερικών εκλεκτόρων ίδιου γνωστικού
αντικειμένου» (εσωτερικών when all experts are internal, neither word when mixed); «Γνωστικό αντικείμενο: «title».»; summary bullets; the introductory paragraph naming
OpenAlex and the current month, with the counting criterion; then per expert «N. Name
(Institution)», the paragraph and «Ενδεικτικές δημοσιεύσεις:» with bullets. Only `done` experts are
included, in the order they were marked.

### 7.8 Bulk import (`app/importer.py`)

1. **Parsing** (`parse_excel`, openpyxl): the first sheet with a header cell «Επώνυμο» in its first
   40 rows. Headers are matched after removing accents and upper-casing, by prefix:
   Γνωστικό Αντικείμενο Μητρώου → `registry_subject` (merged cells carried down), α/α → `seq`,
   Επώνυμο → `surname`, Όνομα → `first_name`, Τμήμα → `department`, Ίδρυμα → `institution`,
   Βαθμίδα → `rank`, Γνωστικό Αντικείμενο μέλους → `member_subject`, ΙΔΙΟ (Ι) ή ΣΥΝΑΦΕΣ (Σ) →
   `same_or_related`, ΑΙΤΙΟΛΟΓΗΣΗ → `justification`, ΦΕΚ → `fek`, Κωδικός ΑΠΕΛΛΑ → `apella_code`.
   Rows without a surname are skipped; at most 500 rows.
2. **Spellings** (`llm.latin_spellings`, batches of 40, effort `low`): 2-5 likely English spellings
   per name (ELOT 743, informal forms such as Σπυρίδων → Spyros, b/v, ch/h variants), plus English
   institution and department names. The deterministic ELOT 743 transliteration (`elot`) is always
   added, and is the only variant if Claude is unavailable. `clean_spellings` drops variants with
   non-Latin letters (Haiku occasionally mixes in Cyrillic), case/accent duplicates, and genitive
   surnames (-ou) when the nominative (-os) is also present.
3. **Candidates** (`find_candidates`): OpenAlex author search for up to 4 variants (variants that
   differ only in word order count once), plus the surname alone (25 results) when an institution
   is known, so a profile under an unexpected first name (George for Γεώργιος) is still found. Merged, scored
   `0.55 × name + 0.35 × institution + 0.10 × activity` where name compares surname and first name
   (initials allowed; a first name less than 70% similar counts as no match) with the candidate's display and alternative names, institution compares the
   register institution (English and original) with current and past OpenAlex affiliations, and
   activity is works/30 capped at 1. Top 5 are kept with their 2 most cited works. The best is
   **Suggested** if its score is at least 0.75, every other candidate is either 0.1 lower or a tiny
   profile (under a fifth of its works, usually a duplicate), and the register institution
   matches a *current* affiliation. Each candidate carries `institution_match` (`current`, `past`,
   `none`); a past-only match is shown in the UI as a warning to check it is the same person.
   When there is no institution at all, the best candidate is Suggested only if it is clearly
   dominant: score at least 0.6, at least 20 works, and at least 5 times the works of every other
   candidate (the others are then usually tiny duplicate profiles).
4. **Review** (UI): per row, choose a candidate, "Not in this list", or a manual search.
   "Select all suggested" fills in suggestions for untouched rows. Nothing is written to the pool
   before **Add selected**.
5. **Adding** (`add_chosen`, background): `add_to_pool` (fetches papers), APELLA field ←
   `member_subject`, all register columns stored as `authors.metadata_json` (shown in the pool as
   "Register: rank · department · institution · ΑΠΕΛΛΑ code"). Optionally, rows with Ι (same
   subject) are marked as subject matter experts of a chosen discipline (§7.7).

Import state lives in `imports` and `import_rows`; a restart marks unfinished matching or adding as
interrupted.

**Import into a discipline.** The discipline page has its own *Import researchers from Excel*: the
same parsing and review, but rows that clearly match a researcher already in the pool (same rule as
Suggested: score ≥ 0.75, current institution when one is given, no close rival) are matched to that
record with no OpenAlex search (`importer.pool_match`, candidate flagged `from_pool`). Everyone added
joins the discipline's shortlist, optionally marked Internal or External there (`imports.discipline_id`,
`imports.elector_type`).

#### 7.8.1 Single-researcher search (`importer.search_person`)

The "Add researchers" search box uses the same matching as the import, for one person:
- ORCID iDs and OpenAlex IDs are looked up directly and returned as the single, suggested candidate.
- If the name or the institution contains Greek letters, `llm.latin_spellings` (cheap model) is
  called with one row whose `full_name` is the typed text, giving Latin spellings and the
  institution's English name. Latin-script input skips Claude entirely.
- The ELOT 743 transliteration (or the typed Latin name) is added in both word orders, because
  Greek registers often put the surname first. Spellings pass through `clean_spellings`.
- `find_candidates` then searches OpenAlex with up to 4 variants, scores, attaches top works and
  applies the same Suggested rules (including the "clearly dominant" rule when no institution is given).
- If Claude is unavailable, the search still runs on the deterministic transliteration.

### 7.9 Discovery (`openalex.discover_authors`, `service.discover`)

For each subarea, one grouped query
`/works?search=<subarea name>&filter=from_publication_date:<year>-01-01&group_by=authorships.author.id`.
Each author's count is divided by the top count for that subarea and multiplied by the subarea
weight; the sums rank authors. The top `limit` are fetched in one `/authors?filter=openalex:A1|A2|...`
call. The search text is the subarea name only (a heuristic, see §10). Tested live: an ML query
returned Bengio, Van Gool, Schuller, Watanabe and similar.

### 7.10 Model per task (`config.model_for`, `llm._parse`)

Every Claude call names a task; `settings.model_for(task)` picks the model: `MODEL_<TASK>` if set,
otherwise the tier default.

| Task | Function | Default model | Why |
|---|---|---|---|
| decompose | `decompose_field` | Opus 5.5 | Once per discipline; quality drives every score. |
| screen | `screen_profiles` | Haiku 5.5 | Relevance of short profiles when screening a pool (§7.17). |
| judge | `judge_request` / `judge_match` | Sonnet 5.5 | First-pass match % and justification (§7.16). |
| review | `review_request` | Opus 5.5 | Checks and refines selected first-pass scorings (§7.16). |
| formal | `formal_subject_match`, `title_identity`, `parent_subject` | Sonnet 5.5 | APELLA subject vs discipline title; whether a near-identical subject is the same title (identity rule); whether a broader subject contains the discipline (§7.11). |
| baseline | `relevance_justification` | Sonnet 5.5 | Rewrites a justification; less reasoning needed. |
| classify | `classify_in_field` | Haiku 5.5 | Yes/no per paper title, high volume (every ranked researcher and every expert). |
| greek_summary | `greek_field_summary` | Opus 5.5 | Formal Greek text, once per discipline. |
| greek_expert | `greek_expert_justification` | Opus 5.5 | Formal Greek text for the committee. |
| spelling | `latin_spellings` | Haiku 5.5 | Greek-to-Latin name spellings for import matching. |
| suggest | `suggest_subarea`, `check_subareas` | Haiku 5.5 | Helpers for subareas entered by hand (§7.19). |

Haiku models do not support server-side fallback, so `fallbacks` is sent only for non-Haiku models.
Matching import rows to OpenAlex candidates (`importer.score_candidate`) uses no LLM at all.
`/api/status` reports the model per task.

### 7.11 Legal criteria for same-subject electors (`app/legal.py`, `rules/elector_rules.md`)

The committee's rules (Greek, in the rules file) are merged with the tool's evidence like this:

| Path | Condition | Evidence used |
|---|---|---|
| `identity` | APELLA subject identical to the discipline title under the discipline's identity rule (internal or external) | `literal_identity`: equal after removing case, accents, quotes and punctuation; with rule `translation` or `near`, also subjects with formal score ≥ 85 that Claude confirms as the same title translated (`title_identity`), or (rule `near`) any such subject |
| `internal_50` | internal, not identical, ≥ 50% of the work in the subject (by exception) | `in_field_percent` from the paper classification |
| `external_field` | external, not identical, same scientific field and an extensive record | same field (see below) and `in_field_publications ≥ EXTENSIVE_MIN_PAPERS` |
| `not_met` | none of the above | at most a related-subject elector |
| `type_missing` | not identical and the elector type is not set | |

**Same scientific field** (`service.same_field_for`, in this order): the committee's override for
this researcher in this discipline (true/false with a required note, shown in the reason); formal
score ≥ `FORMAL_SAME_FIELD`; the APELLA subject is a broader subject that contains the discipline
(«parent», e.g. "Chemical Engineering" or «Γενική Χημική Τεχνολογία»), from the committee's ruling
on that subject or else the AI's answer; without an APELLA subject, the judge's reading of the work.
The row shows which basis applied (manual, formal, parent, parent confirmed or rejected, work).

**Grey-zone subjects.** Subjects with formal score 30–59 are asked once per discipline
(`parent_subject`, Sonnet, generic examples in the prompt) during ranking, or in the background when a
ranking is viewed; answers are kept in `discipline_subjects` across text edits, grouped by
`legal.subject_key` (case, accents, punctuation and "και/and" ignored), and mixed AI answers for one
subject are flagged. The discipline page lists them; a committee ruling (yes / no / clear) applies to
everyone with that subject.

**Paper basis.** The counts for the 50% test and the extensive record use the discipline's legal
basis (`core` or `broad`; default `LEGAL_SHARE_BASIS`), recomputed from stored core and adjacent
counts (`service.legal_counts`). Unclassified papers (§7.3) are left out of the denominator.

**Reason.** Every path carries a `reason` with the numbers and, when not met, a `short` form (e.g.
"not met: internal, 23% < 50%"), shown on the badge and in the row details.

The path is computed when shown (`service.legal_for` for rankings, `experts.legal_for` for
experts), from the stored evidence and the researcher's *current* APELLA subject and type, so
editing those updates it at once. `stale` is set when the APELLA subject changed after the
same-field judgment; re-score or regenerate to refresh it. The ranking percentage itself is
unchanged by the criteria. Importing from the register sets the type to external when unset.

### 7.12 Researcher lists: filter and sort (UI)

The pool, the discipline's researcher listing and the "selected researchers" picker have a
filter box and a sort menu (default order, surname A–Z, Z–A). Filtering is instant and client-side
over name, alternative names, current and past affiliations, register data and APELLA subject.
Text is folded to one spelling: accents removed, Greek transliterated (ου→ou, μπ→b, θ→th, …,
y→i, ph→f), so «Κοκκόρης», "kokkoris" and "Kokkóris" match each other. Surname sorting uses the
last word of the name. The listing also has two independent filters, *Experts / Relevant only* and *Internal / External / Type
not set*; each row carries its own **Expert** tick and **Internal / External** selector (both per
discipline), so any combination is possible.

### 7.13 Access: public viewing, password for changes (`app/auth.py`)

With `ADMIN_PASSWORD` set, a middleware returns 401 for every `/api/` request except reads, and
for the reads that spend money or only serve editing (`GET /api/authors/search`,
`/api/disciplines/{id}/discover`, `/api/imports...`). Viewing disciplines, runs, rankings, experts
and the Word export stays public. `POST /api/login {password}` sets an HttpOnly, SameSite=Strict
cookie (`<expiry>.<HMAC>` keyed by the password, 30 days, Secure behind HTTPS); `POST
/api/logout` clears it; a wrong password waits 1 s. `/api/status` reports `auth_required` and
`can_edit`. In the UI, viewers see no editing controls (CSS class `ed` hidden, `ro` inert under
`body.readonly`); a 401 opens the sign-in box and retries once. The header's top right carries
«© Konstantinos E Kakosimos» linking to https://kkakosim.github.io (no footer); the model name is no longer
shown on the page.

### 7.14 Three criteria, the combined score and per-discipline roles

The pool is global; **Internal / External** and **Expert** are properties of a researcher *within a
discipline* (`discipline_members`, `discipline_experts`). Following the legal framing, each ranked
researcher gets three separate scores (0-100) for the discipline:

| Criterion | Source | Notes |
|---|---|---|
| Formal title | `service.formal_match`: APELLA subject vs discipline. 100 for literal identity (no Claude call). Otherwise Claude (`formal` task, Sonnet 5.5, effort low) sees the discipline text and subareas and returns a `relation` (same_subject, same_field, same_branch, other) and `core_coverage` 0-100; `llm.formal_score` places the score inside the relation's band (85-99, 60-84, 30-59, 0-29) by the coverage. (A first version asking directly for a 0-100 score gave 40 to three quite different subjects.) | Cached in `formal_matches`. Computed during ranking and, in the background, for every discipline when an APELLA subject is saved. ≥ 60 (relation same_subject or same_field) means "same scientific field" for the legal path and the Greek text, alongside a broader "parent" subject and the committee's override (§7.11); the judge's own same-field opinion is used only when there is no APELLA subject. Never computed while serving a page (viewing costs nothing). |
| Subarea analysis | the existing match % (§7.3) | Claude judgment + similarity over the subareas. |
| Article share | `in_field_percent` from the paper classification (core + adjacent by default) | §7.7 step 2. |

**Combined** = weighted mean of the three with the discipline's balance (`weights_json`, default
from `WEIGHT_*` = 0.5 / 0.3 / 0.2, i.e. the formal title weighs most). A missing criterion (no
APELLA subject, or an old result without the article share) is left out and the rest renormalized;
the UI flags "no APELLA subject". The ranking is ordered by combined score and can be sorted by any
of the four, or by surname.

The balance is set with a triangle control (barycentric coordinates: corners formal title,
subareas, articles; the point's weights always sum to 1, rounded to whole percents). Dragging
recomputes the combined scores and the order instantly in the browser with no AI calls; on release
it is stored for the discipline (signed-in users; viewers can explore without saving). **Reset to
default** returns to the `.env` balance. The baseline (§7.6) still compares the subarea analysis
score; its cut line shows only when sorting by subareas.

**Article share.** The criterion is (core + w × adjacent papers) / all papers, with the adjacent weight
w set per discipline next to the subarea settings (default 0: core only, so broad "adjacent" counts do
not push everyone towards 100%). Stored with the subarea settings (`adjacent_weight` in
`PUT /api/disciplines/{id}/subarea_aggregation`), recomputed without Claude. Rows, details and the
Excel export also show the raw counts and the core and core + adjacent shares side by side, and the
list can sort by either. The legal 50%
test and the Greek texts use the discipline's legal basis (default `LEGAL_SHARE_BASIS`). Every expert marked by hand gets a Greek
justification whatever the scores (on **Generate texts**), phrased by the legal path.

**Subarea criterion (peaks).** A few very strong subareas count more than a plain average: the
subarea criterion is `peak_share × mean(best peak_k subarea scores) + (1 − peak_share) × weighted
mean` (the weighted mean is `overall_percent`), never lower than the weighted mean, with `peak_k`
capped at all but one subarea. Set per discipline under the balance control (stored in
`disciplines.subagg_json`, `PUT /api/disciplines/{id}/subarea_aggregation {peak_k, peak_share}`; no
body resets to `.env`). Recomputed from stored subarea scores in the browser and server: no Claude
call. The row details show the formula with the numbers used.

### 7.15 Ranking options, cost estimate, export

- **Re-fetch papers** and **Re-score all** are separate options, both off by default. Default
  behaviour: papers come from the cache unless older than `CACHE_MAX_AGE_DAYS`; a stored result is
  reused while the discipline key is unchanged and the researcher's papers are the same set
  (`works_fingerprint`, sha1 of the sorted paper ids; results made before this compare times
  instead). So a re-fetch that brings no new papers costs no Claude calls.
- Each row shows when the papers were fetched and when the researcher was scored (`scored_at`).
- **Estimate** (`POST /api/disciplines/{did}/runs/estimate`, same body as a run, no external calls):
  how many researchers would be scored or reused, paper fetches and OpenAlex requests, and a rough
  Claude cost from typical prompt sizes (`service.PRICES`, per-task models). Shown live under the
  Rank button.
- **Re-weighting** never calls Claude: the browser recomputes the combined score from the three
  stored criteria; the server only stores the weights. The three weights can also be typed (the
  typed one is kept, the other two share the rest in their current proportion).
- **Excel export** (`GET /api/runs/{id}/export.xlsx`, public like the page): rank, name,
  institution, ORCID, OpenAlex ID, APELLA subject, type, expert, combined, the three criteria, the
  formal-title reason, legal path (English and Greek), papers in the discipline, fetch and scoring
  dates, with the balance used in the header.
- The judge receives each paper once (subareas list their most similar paper ids), about a third
  less input than sending papers per subarea.

### 7.16 Tiered scoring and overnight batches

- **Tiers.** Sonnet (`judge`) scores every researcher. Then Opus (`review`) checks selected
  scorings: the top `REVIEW_TOP_N` of the ranking by combined score, subarea scores within
  `REVIEW_BAND` points of `REVIEW_THRESHOLD`, and researchers without an APELLA subject whose record
  is extensive (there the judge's same-field verdict decides the external path). The reviewer sees
  the first assessment, the publication profile and the titles of the papers most similar to each
  subarea (stored with the result as `digest`), not the abstracts, so it costs about half a judge
  call. It returns corrected scores, justifications and same-field verdict plus a `review_note`;
  `service.apply_review` keeps the first pass under `result.review.first_pass`. A failed review
  leaves the first pass and sets `review_error`.
- Results scored by Opus before tiering count as reviewed. The discipline key keeps
  `CLAUDE_MODEL` (not the judge model), so those results stay reusable.
- The 50% article share and the paper counts come from the paper classifier (Haiku), not the
  judge, so the review does not change them.
- **Overnight (batch).** The ranking option sends all judge and classification requests as one
  Message Batch (half price; usually under an hour, at most 24 h), then the reviews as a second
  batch. The prepared state is saved in `runs.batch_json`, so a restart resumes waiting
  (`service.resume_batch_runs`). Formal-title matches run directly (cached, few).
- **Usage log.** Every call's tokens go to the `usage` table (task, model, batch flag, optional tag),
  for real cost figures. `scripts/compare_judges.py <discipline id> [ids]` scores a few researchers
  with Sonnet, with Opus and with Sonnet + Opus review, and prints scores and cost per researcher
  (spends real money; saves no results).

### 7.17 Screening a large pool (`app/screening.py`)

Rankings should not run Claude over a whole large pool. A screening builds a shortlist per discipline:

1. **Stage 0, free.** For each pool member: the similarity of their stored papers to the subareas
   (the embedding measure of §7.3, computed locally) and the cached formal-title match. Pass if
   similarity ≥ `SCREEN_MIN_SIMILARITY`, formal ≥ `SCREEN_MIN_FORMAL`, or already an expert; at least
   `SCREEN_MIN_KEEP` pass (best similarity). New APELLA subjects get a formal match (Sonnet, cached).
2. **Stage 1, Haiku on profiles.** Only stage-0 passers, 20 per call: APELLA subject, top topics,
   top keywords, ten most cited titles (no abstracts). Rating 0-100 and a short reason. Ratings are
   kept and reused while the discipline text is unchanged. `SCREEN_AI=off` skips this stage.
3. **Stage 2, the user.** Suggested researchers (passed stage 0 and rated ≥ `SCREEN_AI_MIN`, or formal
   ≥ `SCREEN_MIN_FORMAL`, or experts) are pre-ticked; the user adjusts and confirms the shortlist.

Researchers can also be added by hand, without a screening: tick them in the pool list and **Add to the
shortlist of** a discipline, or tick them in the Rank section's pick list and **Add ticked to the
shortlist**. The pick list has **Tick all shown** (after a filter), **Untick all** and **Tick the
shortlist**. The Rank section also offers **The researchers of the latest ranking** (`scope:
"last_run"` in the run body) to re-rank them in one go.

Rankings without explicit researchers, and **Re-score all**, then cover only the shortlist. A pool
above `SCREEN_REQUIRED_ABOVE` cannot be ranked as a whole without one. The UI shows the funnel
counts (pool → stage 0 → rated → suggested → selected) and the cost of a screening (cents for
hundreds of researchers). Stored in `disciplines.screen_json`.

### 7.18 Settings page (`app/settings_admin.py`)

`config.SECTIONS` lists the settings the page shows, by section: models, scoring defaults, legal
criteria, second check, screening, papers and cache, page. Values changed on the page go to the
`app_settings` table and are applied at once: `settings_admin.apply()` rebuilds the settings from
`.env` plus these overrides and installs them in every app module (also at start-up). `MODEL_<TASK>`
overrides are set in the process environment. Secrets (`ANTHROPIC_API_KEY`, `ANTHROPIC_WORKSPACE_ID`,
`OPENALEX_API_KEY`, `ADMIN_PASSWORD`) are shown only as set / not set. Paths and the embedding model
are read-only. Changing `AI_WEIGHT`, `LEGAL_SHARE_BASIS` or `CLAUDE_MODEL` changes the discipline key,
so the next ranking re-scores.

### 7.19 Subareas by hand (`service.set_subareas`, `suggest_subarea`, `check_subareas`)

On the discipline page, **Edit subareas** replaces Claude's decomposition with subareas entered by
hand: name, description, keywords and an optional importance % (at most 15, unique names; weights
are normalized, all 0 = equal). Stored in `disciplines.subareas_manual_json` and part of the
discipline key, so the next ranking re-scores. Helpers, all on the cheap model (task `suggest`):

- **Suggest** fills a description and 5–8 keywords from a partial entry, aware of the other subareas;
- the editor shows the sum of the importance values and **Rebalance to 100%**;
- **Check overlaps and coverage** lists overlapping pairs and topics of the description no subarea
  covers, each with **Add as subarea**;
- **Go back to Claude's subareas** returns (`PUT .../subareas` with null).

A peak of K = 1 is allowed (§7.14), so a researcher strong in one subarea is not averaged away.

### 7.20 One list per ranking (`service.retry_failed`, `add_to_run`, `merge_runs`, `delete_run`)

- **Retry failed** scores again, inside the same ranking, researchers that failed or were never
  scored (e.g. a spending limit hit mid-run).
- **Add them to the ranking shown below** (`into_run`) scores selected researchers into an existing
  ranking. Review selection (§7.16) considers the whole list but reviews only the new results.
- **Merge** moves another ranking's results into this one (same discipline key, both finished) and
  deletes the other.
- **Delete** (this ranking, or all other rankings) removes the ranking but keeps the successful scores,
  detached, for reuse.
- The Rank section is folded by default; it opens when a shortlist is confirmed and there are no
  rankings yet, or through **Rank now** on the shortlist banner. After confirming, the screening
  table collapses to a banner ("Shortlist confirmed: N researchers") with **Rank now** and **Edit**.

### 7.21 Updates and work in progress (`service.busy`)

`/api/status` reports `busy`: rankings (not overnight batches, which resume after a restart),
baseline notes, expert texts, imports and screenings in progress. `scripts/deploy-update.sh` refuses
to restart while anything is busy (unless `--force`).

## 8. Data model (SQLite)

| Table | Columns | Notes |
|---|---|---|
| `authors` | `id` PK, `profile_json`, `works_fetched_at`, `in_pool` (0/1), `added_at`, `apella_field`, `metadata_json` (register columns from an import), `elector_type` (legacy, cleared by the migration) | Every looked-up author; pool membership is a flag. |
| `works` | (`author_id`, `id`) PK, `work_json` | Normalized papers per author; replaced on each fetch. |
| `embeddings` | (`work_id`, `model`) PK, `vector_json` | Neural vectors only. `work_id` holds `<work id>:<sha1 of text>` so changed text is re-embedded. |
| `disciplines` | `id` PK, `title`, `description`, `decomposition_json`, `decomposition_key`, `created_at`, `updated_at`, `greek_summary_json`, `greek_summary_key`, `weights_json` (combined-score balance), `screen_json` (latest screening and the confirmed shortlist), `subagg_json` (peak settings and adjacent weight), `subareas_manual_json` (subareas by hand), `identity_mode`, `legal_basis` | |
| `runs` | `id` PK, `discipline_id`, `discipline_key`, `author_ids_json`, `status`, `error`, `created_at`, `finished_at`, `baseline_author_id`, `baseline_status`, `baseline_error`, `batch_json` (phase, batch id, prepared state of a batch run), `options_json` | Added columns come by migration. |
| `app_settings` | `key` PK, `value_json`, `updated_at` | Settings changed on the Settings page (override `.env`). |
| `usage` | `id` PK, `created_at`, `task`, `model`, `input_tokens`, `output_tokens`, `cache_read_tokens`, `batch`, `tag` | Token usage of every Claude call. |
| `discipline_experts` | (`discipline_id`, `author_id`) PK, `status`, `error`, `stats_json`, `heading_name`, `heading_institution`, `justification`, `indicative_json`, `edited`, `created_at`, `updated_at` | Subject matter experts per discipline. |
| `discipline_members` | (`discipline_id`, `author_id`) PK, `elector_type`, `same_field_override` (1/0/NULL), `same_field_note` | Internal / external per discipline. A one-time migration copied the old global value to every discipline the researcher appeared in (a ranking or the expert list). |
| `formal_matches` | (`discipline_id`, `text_key`, `apella_norm`) PK, `score`, `reason`, `created_at`, `same_title`, `parent`, `parent_v` | Cached formal-subject matches; `text_key` hashes the discipline text, rules and model. `same_title`: identity-rule check; `parent`: broader subject check (`parent_v` < `db.PARENT_VERSION` = 2 means an older "no" is asked again). |
| `discipline_subjects` | (`discipline_id`, `apella_norm`) PK, `ai_parent`, `ai_reason`, `decision`, `updated_at` | Grey-zone APELLA subjects per discipline: the AI's answer and the committee's ruling, kept across text edits. |
| `imports` | `id` PK, `filename`, `status` (matching / ready / failed), `error`, `created_at`, `discipline_id`, `elector_type` | Bulk imports; the last two for imports into a discipline's shortlist. |
| `import_rows` | (`import_id`, `row_no`) PK, `data_json`, `status`, `variants_json`, `institution_en`, `candidates_json`, `chosen_author_id`, `error` | Row status: pending, ready, error, adding, added, skipped. |
| `baseline_notes` | (`run_id`, `baseline_author_id`, `author_id`) PK, `justification`, `error`, `created_at` | Relevance justifications for researchers at or above a baseline. |
| `results` | `id` PK, `run_id`, `discipline_id`, `discipline_key`, `author_id`, `status` (done/error), `overall_percent`, `result_json`, `error`, `created_at` | Indexed on (`discipline_key`, `author_id`, `status`) and `run_id`. |

Migration: on first connection, missing `authors.in_pool` / `added_at` / `apella_field` / `metadata_json`,
`disciplines.greek_summary_*`, `runs.baseline_*` and every later column listed above are added (for databases created by earlier versions). An unused `assessments` table from that version may
also exist.

A result (`result_json`) has: `author`, `overall_percent`, `overall_justification`,
`subareas[] {name, weight, ai_score, similarity_score, combined_score, justification,
evidence[] {id, title, year, doi}}`, `method {model, similarity_backend, ai_weight,
papers_considered}`, `cache {source, fetched_at}`, `digest {subarea: [[id, title, year]]}`,
`review {model, note, reasons, first_pass, reviewed_at}` or `review_error`, `legal_inputs` (core,
adjacent, classified and unclassified paper counts, same-field verdict),
`scored_at`, `works_fingerprint`.

## 9. Testing

- `python -m pytest -q` runs 31 offline tests. `tests/conftest.py` makes them ignore `.env`
  (`MATCHER_IGNORE_DOTENV`) and clears `ADMIN_PASSWORD` and tuning variables. OpenAlex functions are monkeypatched; Claude is
  replaced by a real `anthropic.Anthropic` client over an `httpx2.MockTransport` (the SDK uses
  `httpx2`, not `httpx`), so the request shape (model, effort, fallbacks, JSON schema) is checked.
- Covered: discipline CRUD, pool add/remove, whole-pool and subset runs, result reuse, re-scoring
  after an edit, Excel register parsing and ELOT transliteration, the bulk import flow (matching,
  suggestion, manual search, add/skip, APELLA field, expert marking), subject matter experts (statistics, references, hand edits, Word export), APELLA
  field, baseline justifications (including rejection of text naming the baseline),
  discovery, input validation, cut-off Claude output, stale-cache fallback when
  OpenAlex is down, migration of an old database, screening and shortlists, tiered review, retry /
  add / merge / delete of rankings, classification split and fallback after a cut-off or a refusal,
  subareas by hand and their helpers, legal reasons, identity rules, parent subjects, grey-zone
  rulings and overrides, and the per-discipline legal basis.
- Live check (2026-12-08, owner's PC, "Machine learning" discipline, 6 subareas, 25 s for 3
  researchers): Hinton 81.9%, LeCun 80.3%, Rattan Lal (soil science) 10.4%.

## 10. Known limitations and open items

1. **Similarity floor.** With TF-IDF, an unrelated researcher still gets 12-29 similarity points
   per subarea (word coincidences such as "deep tillage"). Options: raise the TF-IDF `lo`
   calibration, or install sentence-transformers (consider `allenai-specter`, trained on
   scientific papers). Calibrate on researchers whose fit the committee already knows.
2. **Default guesses not yet confirmed:** `AI_WEIGHT=0.6`, `CACHE_MAX_AGE_DAYS=30`, top-5 /
   top-8 paper counts, `MAX_WORKS_PER_AUTHOR=1000`, Claude effort `medium`.
3. **Discovery query** uses only the subarea name; using keywords, or OpenAlex topic IDs, may
   give better candidates.
4. **One shared password** (`ADMIN_PASSWORD`), no individual accounts or audit of who changed what.
5. **Background runs are in-process:** use one uvicorn worker; a restart interrupts runs. A job
   queue would be needed for multiple workers.
6. **Cost:** about $0.05 per researcher with Sonnet + selected Opus reviews (measured 2026-12-09:
   Opus only $0.094, Sonnet only $0.046), half with an overnight batch. No spending cap or usage page
   yet (suggested). The first parent-subject check over a large pool cost about $0.44 (94 calls).
7. **Unconfirmed defaults:** `EXTENSIVE_MIN_PAPERS=10`, peak K = 2 / share 0.7, the review and
   screening cutoffs, `NEAR_IDENTITY_MIN=85`, `PARENT_MIN=30`. Per-elector-type weights were
   suggested, not built.
8. **Co-authored papers** are stored once per author (fine for scoring, duplicates storage).
9. **Classification gaps.** Papers that the cheap and mid models both refuse stay unclassified and
   are shown as "N not classified"; a researcher with many of them has a less certain article share.
10. **Baseline threshold** is the baseline's exact overall %. A margin (e.g. "within 5 points") or a
    fixed threshold such as 50% could be offered if the committee prefers.
11. **Leak check is name-based.** It cannot catch indirect identification (e.g. describing the
    baseline's famous paper without naming it); Claude never receives the baseline's papers or
    text, which limits this risk.
12. **Expert statistics depend on OpenAlex and on Claude's classification**, not Scopus; numbers
    will differ somewhat from Scopus exports. `MAX_WORKS_PER_AUTHOR` (1000) caps the paper list;
    raise it for very prolific researchers (the UI warns when the list is incomplete).
13. **Greek grammatical gender** in the justification is inferred from the name; check it and edit
    by hand when needed.
14. Researchers marked as experts below 50% are allowed (the mark is manual) but flagged in the UI.
15. **Import matching** depends on OpenAlex name search; researchers with few indexed papers or
    unusual spellings may need a manual search. ORCID's public search could be added as a second
    source. Match-score weights and the 0.75 suggestion threshold are first guesses.

## 11. Deployment

See [DEPLOYMENT.md](DEPLOYMENT.md): server transp06 (Ubuntu 26.04, Python 3.14), systemd service
`discipline-matcher` (uvicorn on 127.0.0.1:8010, one worker, `--proxy-headers`) under
`/opt/discipline_committee`, the existing nginx with its own `sites-available` file for
`matcher.synathena.io` and `certbot --nginx` for HTTPS, `.env` readable only by the service user,
nightly SQLite backups. Until PR #1 merges the server checks out the PR branch. Updates use
`scripts/deploy-update.sh` (backup, fast-forward, restart, health check, automatic rollback;
`--rollback [--restore-db]` by hand). Deployment was in progress on 2026-12-09.
