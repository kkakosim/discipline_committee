"""Settings, read from the environment (and a local .env file if present)."""
import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


# Light, high-volume tasks run on the fast, cheap model; short writing on the mid model;
# everything else on CLAUDE_MODEL.
FAST_TASKS = {"spelling", "classify"}
MID_TASKS = {"baseline", "formal"}
TASKS = ["decompose", "judge", "formal", "baseline", "classify", "greek_summary", "greek_expert", "spelling"]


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
    # Which papers count for the legal share and record: "core" only, or "broad" (core + adjacent).
    # Combined score: weighted mean of the formal-title match, the subarea analysis and the article share.
    # The formal (APELLA) subject is the primary legal criterion, so it weighs most.
    weight_formal: float = max(0.0, _float("WEIGHT_FORMAL", 0.5))
    weight_subareas: float = max(0.0, _float("WEIGHT_SUBAREAS", 0.3))
    weight_articles: float = max(0.0, _float("WEIGHT_ARTICLES", 0.2))
    legal_share_basis: str = os.getenv("LEGAL_SHARE_BASIS", "broad").strip().lower()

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
