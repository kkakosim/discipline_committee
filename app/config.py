"""Settings, read from the environment (and a local .env file if present)."""
import os
from dataclasses import dataclass

from dotenv import load_dotenv

if not os.getenv("MATCHER_IGNORE_DOTENV"):  # set by the tests, so a local .env can't change them
    load_dotenv()


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


# Light, high-volume tasks run on the fast, cheap model; short writing and the first-pass scoring on the mid model;
# everything else (including the review of selected scorings) on CLAUDE_MODEL.
FAST_TASKS = {"spelling", "classify", "screen", "suggest"}
MID_TASKS = {"baseline", "formal", "judge"}
TASKS = ["decompose", "screen", "judge", "review", "formal", "baseline", "classify", "greek_summary", "greek_expert", "spelling", "suggest"]


@dataclass(frozen=True)
class Settings:
    # Default model for tasks where quality matters; CLAUDE_MODEL_FAST for light tasks.
    claude_model: str = os.getenv("CLAUDE_MODEL", "claude-opus-5-5")
    claude_model_mid: str = os.getenv("CLAUDE_MODEL_MID", "claude-sonnet-5-5")
    claude_model_fast: str = os.getenv("CLAUDE_MODEL_FAST", "claude-haiku-5-5")
    openalex_api_key: str = os.getenv("OPENALEX_API_KEY", "")
    db_path: str = os.getenv("DB_PATH", "data/cache.sqlite3")
    cache_max_age_days: float = _float("CACHE_MAX_AGE_DAYS", 30)
    max_works_per_author: int = int(_float("MAX_WORKS_PER_AUTHOR", 1000))
    embedding_model: str = os.getenv("EMBEDDING_MODEL", "sentence-transformers/all-MiniLM-L6-v2")
    ai_weight: float = min(1.0, max(0.0, _float("AI_WEIGHT", 0.6)))
    # Legal criteria for same-subject electors (text sent to Claude), and the number of in-field papers
    # counted as an "extensive published record" (εκτενές δημοσιευμένο έργο); the law gives no number.
    elector_rules_path: str = os.getenv("ELECTOR_RULES_PATH", "rules/elector_rules.md")
    extensive_min_papers: int = int(_float("EXTENSIVE_MIN_PAPERS", 10))
    # When an APELLA subject counts as identical to the discipline title (default; each discipline can override):
    # literal = same wording; translation = also the same title in another language; near = also near-identical
    # wording (the formal match calls it the same subject, score >= 85).
    identity_mode: str = os.getenv("IDENTITY_MODE", "literal").strip().lower()
    # Which papers count for the legal share and record: "core" only, or "broad" (core + adjacent).
    # Combined score: weighted mean of the formal-title match, the subarea analysis and the article share.
    # The formal (APELLA) subject is the primary legal criterion, so it weighs most.
    weight_formal: float = max(0.0, _float("WEIGHT_FORMAL", 0.5))
    weight_subareas: float = max(0.0, _float("WEIGHT_SUBAREAS", 0.3))
    weight_articles: float = max(0.0, _float("WEIGHT_ARTICLES", 0.2))
    # Subarea criterion: share × mean of the best SUBAREA_PEAK_K subarea scores + (1 - share) × weighted mean of all,
    # so a few very strong subareas count more than a plain average. Share 0: the plain weighted mean.
    subarea_peak_k: int = int(_float("SUBAREA_PEAK_K", 2))
    subarea_peak_share: float = min(1.0, max(0.0, _float("SUBAREA_PEAK_SHARE", 0.7)))
    # Article-share ranking criterion = (core + ARTICLE_ADJACENT_WEIGHT × adjacent papers) / all papers. Default 0 (core
    # only, Kosta 2026-12-09); set per discipline in the UI. Independent of LEGAL_SHARE_BASIS (the legal 50% test).
    article_adjacent_weight: float = min(1.0, max(0.0, _float("ARTICLE_ADJACENT_WEIGHT", 0)))
    legal_share_basis: str = os.getenv("LEGAL_SHARE_BASIS", "broad").strip().lower()
    # Tiered scoring: the judge (MODEL_JUDGE, Sonnet by default) scores everyone; the review model (MODEL_REVIEW,
    # Opus by default) then checks and refines some scorings. REVIEW_MODE: "selected" (the top REVIEW_TOP_N of a
    # ranking, scores within REVIEW_BAND points of REVIEW_THRESHOLD, and cases where the judge's same-field verdict
    # decides the legal path), "all", or "off" (single tier). Opus only: MODEL_JUDGE=claude-opus-5-5, REVIEW_MODE=off.
    review_mode: str = os.getenv("REVIEW_MODE", "selected").strip().lower()
    review_top_n: int = int(_float("REVIEW_TOP_N", 5))
    review_band: float = _float("REVIEW_BAND", 10)
    review_threshold: float = _float("REVIEW_THRESHOLD", 50)
    # Screening a large pool before a ranking (see docs/SPECIFICATION.md, screening). Stage 0 (free): a researcher
    # passes with a paper similarity of at least SCREEN_MIN_SIMILARITY or a formal-title match of at least
    # SCREEN_MIN_FORMAL; at least SCREEN_MIN_KEEP pass (the best by similarity). Stage 1 (Haiku, profiles only):
    # suggested when its relevance is at least SCREEN_AI_MIN. SCREEN_AI=off skips stage 1.
    screen_min_similarity: float = _float("SCREEN_MIN_SIMILARITY", 40)
    screen_min_formal: float = _float("SCREEN_MIN_FORMAL", 60)
    screen_min_keep: int = int(_float("SCREEN_MIN_KEEP", 10))
    screen_ai: bool = os.getenv("SCREEN_AI", "on").strip().lower() not in ("off", "0", "false", "no")
    screen_ai_min: float = _float("SCREEN_AI_MIN", 40)
    # A ranking of the whole pool needs a confirmed shortlist once the pool is larger than this.
    screen_required_above: int = int(_float("SCREEN_REQUIRED_ABOVE", 40))
    # A formal-title match at or above this counts as "same scientific field" for the legal test.
    formal_same_field: float = _float("FORMAL_SAME_FIELD", 60)
    # Score colours in the page: red below COLOR_RED_BELOW, orange up to COLOR_GREEN_FROM, green from there.
    color_red_below: float = _float("COLOR_RED_BELOW", 35)
    color_green_from: float = _float("COLOR_GREEN_FROM", 70)

    def elector_rules(self) -> str:
        """The rules text without <!-- comments -->, or "" if the file is missing."""
        try:
            text = open(self.elector_rules_path, encoding="utf-8").read()
        except OSError:
            return ""
        import re
        return re.sub(r"<!--.*?-->", "", text, flags=re.S).strip()

    def model_for(self, task: str) -> str:
        """Model for one task. MODEL_<TASK> in the environment overrides the default tier."""
        override = os.getenv(f"MODEL_{task.upper()}", "").strip()
        if override:
            return override
        if task in FAST_TASKS:
            return self.claude_model_fast
        return self.claude_model_mid if task in MID_TASKS else self.claude_model

    @property
    def llm_available(self) -> bool:
        # The SDK also accepts other credential sources (e.g. `ant auth login`),
        # so an unset key is not proof there are no credentials; we only use
        # this to show a hint in the UI.
        return bool(os.getenv("ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_AUTH_TOKEN"))


settings = Settings()


# ---------- the Settings page: which variables it shows and which it may change ----------
# (env name, attribute or None for MODEL_<TASK>, type, min, max or choices, help). Secrets are never listed with values.
SECTIONS = [
    ("Models", [
        ("CLAUDE_MODEL", "claude_model", "str", None, None, "Strong tier: subareas, the second check, Greek texts."),
        ("CLAUDE_MODEL_MID", "claude_model_mid", "str", None, None, "Mid tier: first-pass scoring, formal-title match, baseline notes."),
        ("CLAUDE_MODEL_FAST", "claude_model_fast", "str", None, None, "Cheap tier: name spellings, paper classification, screening."),
        *[(f"MODEL_{t.upper()}", None, "str", None, None, f"Override for the '{t}' task (empty: its tier).") for t in TASKS],
    ]),
    ("Scoring defaults (each discipline can set its own)", [
        ("WEIGHT_FORMAL", "weight_formal", "float", 0, 1, "Combined score: weight of the formal title."),
        ("WEIGHT_SUBAREAS", "weight_subareas", "float", 0, 1, "Combined score: weight of the subarea analysis."),
        ("WEIGHT_ARTICLES", "weight_articles", "float", 0, 1, "Combined score: weight of the article share."),
        ("SUBAREA_PEAK_K", "subarea_peak_k", "int", 1, 10, "Subarea analysis: how many best subareas form the peak part."),
        ("SUBAREA_PEAK_SHARE", "subarea_peak_share", "float", 0, 1, "Subarea analysis: share of the peak part (0 = plain weighted mean)."),
        ("ARTICLE_ADJACENT_WEIGHT", "article_adjacent_weight", "float", 0, 1, "Article share: weight of adjacent papers (0 = core only)."),
        ("AI_WEIGHT", "ai_weight", "float", 0, 1, "Per subarea: share of the AI score vs text similarity. Changing it re-scores rankings."),
    ]),
    ("Legal criteria", [
        ("LEGAL_SHARE_BASIS", "legal_share_basis", "choice", ["core", "broad"], None, "Papers counted for the 50% test and the extensive record. Changing it re-scores rankings."),
        ("EXTENSIVE_MIN_PAPERS", "extensive_min_papers", "int", 0, 1000, "In-field papers that count as an extensive published record."),
        ("IDENTITY_MODE", "identity_mode", "choice", ["literal", "translation", "near"], None, "Default for when an APELLA subject counts as identical to the discipline title: literal wording; or also its translation; or also near-identical wording. Each discipline can override it."),
        ("FORMAL_SAME_FIELD", "formal_same_field", "float", 0, 100, "Formal-title match at or above this counts as the same scientific field."),
        ("ELECTOR_RULES_PATH", "elector_rules_path", "readonly", None, None, "File with the legal text sent to the AI (edit the file itself)."),
    ]),
    ("Second check (tiered scoring)", [
        ("REVIEW_MODE", "review_mode", "choice", ["selected", "all", "off"], None, "Which first-pass scorings the strong model checks."),
        ("REVIEW_TOP_N", "review_top_n", "int", 0, 100, "Check the top N of each ranking."),
        ("REVIEW_THRESHOLD", "review_threshold", "float", 0, 100, "Check subarea scores near this value…"),
        ("REVIEW_BAND", "review_band", "float", 0, 50, "…within this many points."),
    ]),
    ("Screening large pools", [
        ("SCREEN_MIN_SIMILARITY", "screen_min_similarity", "float", 0, 100, "Free step: pass with paper similarity at least this."),
        ("SCREEN_MIN_FORMAL", "screen_min_formal", "float", 0, 100, "Free step: or with a formal-title match at least this."),
        ("SCREEN_MIN_KEEP", "screen_min_keep", "int", 0, 1000, "At least this many pass the free step."),
        ("SCREEN_AI", "screen_ai", "bool", None, None, "Rate the profiles of those who pass with the cheap model."),
        ("SCREEN_AI_MIN", "screen_ai_min", "float", 0, 100, "Rating needed to be suggested."),
        ("SCREEN_REQUIRED_ABOVE", "screen_required_above", "int", 0, 100000, "A pool larger than this must be screened before ranking it whole."),
    ]),
    ("Papers and cache", [
        ("CACHE_MAX_AGE_DAYS", "cache_max_age_days", "float", 0, 3650, "Papers older than this are fetched again on next use."),
        ("MAX_WORKS_PER_AUTHOR", "max_works_per_author", "int", 1, 10000, "Cap on papers fetched per researcher (newest first)."),
        ("EMBEDDING_MODEL", "embedding_model", "readonly", None, None, "Text-similarity model (needs a restart and reinstall to change)."),
        ("DB_PATH", "db_path", "readonly", None, None, "Database file."),
    ]),
    ("Page", [
        ("COLOR_RED_BELOW", "color_red_below", "float", 0, 100, "Scores below this are red."),
        ("COLOR_GREEN_FROM", "color_green_from", "float", 0, 100, "Scores from this are green; in between orange."),
    ]),
]
SECRETS = ["ANTHROPIC_API_KEY", "ANTHROPIC_WORKSPACE_ID", "OPENALEX_API_KEY", "ADMIN_PASSWORD"]
BASE_SETTINGS = settings          # as read from .env at start-up
BASE_MODEL_ENV = {f"MODEL_{t.upper()}": os.getenv(f"MODEL_{t.upper()}", "") for t in TASKS}
