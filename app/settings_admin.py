"""The Settings page: show the configuration and keep page-made changes in the database (they override .env).

Secrets (API keys, the password) are never returned or changed here. A change applies at once to the running app:
the settings object is replaced in every app module.
"""
from __future__ import annotations

import dataclasses
import os
import sys

from . import config, db


def _entries():
    for section, items in config.SECTIONS:
        for env, attr, typ, lo, hi, help_ in items:
            yield section, env, attr, typ, lo, hi, help_


def _typed(typ: str, lo, hi, raw):
    if typ == "bool":
        if isinstance(raw, bool):
            return raw
        return str(raw).strip().lower() not in ("off", "0", "false", "no", "")
    if typ == "choice":
        v = str(raw).strip().lower()
        if v not in lo:
            raise ValueError(f"must be one of {', '.join(lo)}")
        return v
    if typ in ("int", "float"):
        v = float(raw)
        if lo is not None and v < lo or hi is not None and v > hi:
            raise ValueError(f"must be between {lo} and {hi}")
        return int(round(v)) if typ == "int" else v
    return str(raw).strip()


def apply() -> None:
    """Rebuild the settings from .env plus the stored overrides, and install them in every app module."""
    over = db.get_app_settings()
    changes = {}
    for _, env, attr, typ, lo, hi, _h in _entries():
        if env not in over or typ == "readonly":
            continue
        try:
            val = _typed(typ, lo, hi, over[env])
        except (TypeError, ValueError):
            continue
        if attr:
            changes[attr] = val
        else:  # MODEL_<TASK> is read from the environment by Settings.model_for
            os.environ[env] = val
    for env, base in config.BASE_MODEL_ENV.items():
        if env not in over:
            if base:
                os.environ[env] = base
            else:
                os.environ.pop(env, None)
    new = dataclasses.replace(config.BASE_SETTINGS, **changes)
    for name, mod in list(sys.modules.items()):
        if (name == "app" or name.startswith("app.")) and isinstance(getattr(mod, "settings", None), config.Settings):
            setattr(mod, "settings", new)


def describe() -> dict:
    over = db.get_app_settings()
    cur = config.settings
    sections: dict[str, list] = {}
    for section, env, attr, typ, lo, hi, help_ in _entries():
        value = getattr(cur, attr) if attr else os.getenv(env, "")
        base = getattr(config.BASE_SETTINGS, attr) if attr else config.BASE_MODEL_ENV.get(env, "")
        sections.setdefault(section, []).append({
            "env": env, "value": value, "env_value": base, "type": typ, "editable": typ != "readonly",
            "min": lo if typ in ("int", "float") else None, "max": hi, "choices": lo if typ == "choice" else None,
            "source": "page" if env in over else ("env" if os.getenv(env) not in (None, "") or env in config.BASE_MODEL_ENV and base else "default"),
            "help": help_})
    return {"sections": [{"name": k, "items": v} for k, v in sections.items()],
            "secrets": [{"env": k, "set": bool(os.getenv(k))} for k in config.SECRETS]}


def update(values: dict) -> dict:
    """values: ENV -> new value, or None to go back to the .env value. Unknown, read-only or secret names are refused."""
    known = {env: (typ, lo, hi) for _, env, _a, typ, lo, hi, _h in _entries()}
    clean: dict = {}
    for env, raw in values.items():
        if env not in known or known[env][0] == "readonly":
            raise ValueError(f"{env} cannot be changed here")
        typ, lo, hi = known[env]
        if raw is None or (typ == "str" and str(raw).strip() == "" and env.startswith("MODEL_")):
            clean[env] = None
            continue
        try:
            clean[env] = _typed(typ, lo, hi, raw)
        except (TypeError, ValueError) as e:
            raise ValueError(f"{env}: {e}") from e
    db.set_app_settings(clean)
    apply()
    return describe()
