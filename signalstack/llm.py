"""LLM access layer.

* Free-tier providers only: Google Gemini API, Groq, OpenRouter ``:free`` models, Cerebras, or a local Ollama.
* Every call asks for JSON and is validated against a Pydantic model; invalid output is retried with the
  validation error fed back to the model.
* Provider fallback, a per-provider minimum interval (free tiers are rate limited), 429 back-off,
  a response cache (re-runs cost nothing) and a usage log.

The model is *never* treated as a source of truth: callers validate quotes and citations against stored
records (see analysis.py and brief.py).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
import types
import typing
from datetime import datetime, timezone
from typing import Callable, Type, TypeVar

import requests
from pydantic import BaseModel, ValidationError

from . import db
from .config import settings

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)

SYSTEM_GUARDRAILS = (
    "You are the analysis engine of a company-intelligence product used by founders. "
    "Be specific to the company described. Never invent facts, companies, URLs, dates, numbers or quotes. "
    "Only use information present in the provided material unless the task explicitly allows general knowledge, "
    "and say 'unknown' when the material does not say. Always reply with a single valid JSON object."
)


class LLMError(RuntimeError):
    pass


class LLMUnavailable(LLMError):
    pass


# --- test hook -------------------------------------------------------------------------------------------
_override: Callable[[str, str, str, str], str] | None = None


def set_override(fn: Callable[[str, str, str, str], str] | None) -> None:
    """Tests install a fake model here: fn(task, system, user, tier) -> raw text."""
    global _override
    _override = fn


# --- providers -------------------------------------------------------------------------------------------
_locks: dict[str, threading.Lock] = {}
_last_call: dict[str, float] = {}
_disabled_until: dict[str, float] = {}


def _provider_config(name: str) -> dict | None:
    s = settings
    if name == "gemini" and s.gemini_api_key:
        return {"type": "gemini", "key": s.gemini_api_key, "smart": s.gemini_model_smart, "fast": s.gemini_model_fast}
    if name == "groq" and s.groq_api_key:
        return {"type": "openai", "base": "https://api.groq.com/openai/v1", "key": s.groq_api_key,
                "smart": s.groq_model_smart, "fast": s.groq_model_fast}
    if name == "openrouter" and s.openrouter_api_key:
        return {"type": "openai", "base": "https://openrouter.ai/api/v1", "key": s.openrouter_api_key,
                "smart": s.openrouter_model_smart, "fast": s.openrouter_model_fast}
    if name == "cerebras" and s.cerebras_api_key:
        return {"type": "openai", "base": "https://api.cerebras.ai/v1", "key": s.cerebras_api_key,
                "smart": s.cerebras_model_smart, "fast": s.cerebras_model_fast}
    if name == "ollama":
        return {"type": "openai", "base": s.ollama_url.rstrip("/") + "/v1", "key": "ollama",
                "smart": s.ollama_model_smart, "fast": s.ollama_model_fast}
    return None


def available_providers() -> list[str]:
    if _override:
        return ["fake"]
    return [p for p in settings.llm_providers if _provider_config(p)]


class _RateLimited(Exception):
    def __init__(self, wait: float, msg: str):
        super().__init__(msg)
        self.wait = wait


class _Transient(Exception):
    """Provider overloaded / temporarily unavailable (HTTP 500/502/503/504, timeouts): worth waiting and retrying."""


class _ModelMissing(Exception):
    """The configured model ID does not exist (retired or mistyped)."""


def _raise_for_status(r: "requests.Response", label: str) -> None:
    if r.status_code == 429:
        raise _RateLimited(_retry_after(r, 20), r.text[:300])
    if r.status_code in (500, 502, 503, 504):
        raise _Transient(f"{label} HTTP {r.status_code}: {r.text[:200]}")
    if r.status_code == 404 or "model_not_found" in r.text or ("model" in r.text.lower() and "not found" in r.text.lower()
                                                               and r.status_code == 400):
        raise _ModelMissing(f"{label} HTTP {r.status_code}: {r.text[:200]}")


def _call_gemini(cfg: dict, model: str, system: str, user: str, temperature: float, extras: bool = True) -> str:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    gen: dict = {"responseMimeType": "application/json", "maxOutputTokens": 32768}
    if extras:
        if model.startswith("gemini-3"):
            # Gemini 3.x: sampling params are deprecated; control cost/latency via the thinking level instead.
            level = os.getenv("GEMINI_THINKING_LEVEL", "low")
            if level:
                gen["thinkingConfig"] = {"thinkingLevel": level}
        else:
            gen["temperature"] = temperature
    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": gen,
    }
    r = requests.post(url, json=body, headers={"x-goog-api-key": cfg["key"]}, timeout=settings.llm_timeout)
    if r.status_code == 400 and extras and any(k in r.text for k in ("thinking", "temperature", "Invalid JSON payload")):
        return _call_gemini(cfg, model, system, user, temperature, extras=False)
    _raise_for_status(r, f"gemini/{model}")
    if r.status_code >= 400:
        raise LLMError(f"gemini HTTP {r.status_code}: {r.text[:400]}")
    data = r.json()
    try:
        parts = data["candidates"][0]["content"]["parts"]
        return "".join(p.get("text", "") for p in parts if not p.get("thought"))
    except (KeyError, IndexError) as e:
        raise LLMError(f"gemini: unexpected response {str(data)[:300]}") from e


def _call_openai(cfg: dict, model: str, system: str, user: str, temperature: float, json_mode: bool = True,
                 effort: bool = True) -> str:
    body = {"model": model, "temperature": temperature,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    if effort and "gpt-oss" in model and os.getenv("REASONING_EFFORT", "low"):
        body["reasoning_effort"] = os.getenv("REASONING_EFFORT", "low")   # reasoning models: keep tokens/latency down
    r = requests.post(cfg["base"] + "/chat/completions", json=body,
                      headers={"Authorization": f"Bearer {cfg['key']}"}, timeout=settings.llm_timeout)
    if r.status_code == 400 and json_mode and "response_format" in r.text:
        return _call_openai(cfg, model, system, user, temperature, json_mode=False, effort=effort)
    if r.status_code == 400 and effort and "reasoning_effort" in r.text:
        return _call_openai(cfg, model, system, user, temperature, json_mode=json_mode, effort=False)
    _raise_for_status(r, f"{cfg['base']}/{model}")
    if r.status_code >= 400:
        raise LLMError(f"{cfg['base']} HTTP {r.status_code}: {r.text[:400]}")
    data = r.json()
    try:
        return data["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError) as e:
        raise LLMError(f"unexpected response {str(data)[:300]}") from e


def _retry_after(r: requests.Response, default: float) -> float:
    try:
        return float(r.headers.get("retry-after", default))
    except ValueError:
        return default


def _record_usage(provider: str, model: str, chars: int, ok: bool) -> None:
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        db.ex("INSERT INTO llm_usage(day,provider,model,calls,failures,prompt_chars) VALUES(?,?,?,?,?,?) "
              "ON CONFLICT(day,provider,model) DO UPDATE SET calls=calls+excluded.calls, "
              "failures=failures+excluded.failures, prompt_chars=prompt_chars+excluded.prompt_chars",
              [day, provider, model, 1, 0 if ok else 1, chars])
    except Exception:  # usage logging must never break a run
        pass


def complete(task: str, system: str, user: str, tier: str = "smart", temperature: float = 0.2,
             only: list[str] | None = None) -> str:
    """Raw completion with provider fallback and rate limiting (``only`` restricts the providers tried)."""
    if _override:
        return _override(task, system, user, tier)
    providers = [p for p in available_providers() if not only or p in only]
    if not providers:
        raise LLMUnavailable(
            "No LLM provider configured. Set GEMINI_API_KEY or GROQ_API_KEY (free tiers) or run Ollama locally "
            "and set LLM_PROVIDERS=ollama. See README → Configuration.")
    errors = []
    env_name = {"gemini": "GEMINI", "groq": "GROQ", "openrouter": "OPENROUTER", "cerebras": "CEREBRAS", "ollama": "OLLAMA"}
    for name in providers:
        if _disabled_until.get(name, 0) > time.time():
            errors.append(f"{name}: temporarily disabled after quota errors")
            continue
        cfg = _provider_config(name)
        # Try the requested tier's model first, then the provider's other model (e.g. Flash-Lite when Flash is overloaded).
        models = list(dict.fromkeys([cfg.get(tier, cfg["smart"]), cfg["fast"] if tier == "smart" else cfg["smart"]]))
        lock = _locks.setdefault(name, threading.Lock())
        provider_dead = False
        for model in models:
            if provider_dead:
                break
            transient = 0
            for attempt in range(6):
                wait = 0.0
                with lock:
                    gap = settings.llm_min_interval - (time.time() - _last_call.get(name, 0))
                    if gap > 0 and name != "ollama":
                        time.sleep(gap)
                    _last_call[name] = time.time()
                    try:
                        if cfg["type"] == "gemini":
                            out = _call_gemini(cfg, model, system, user, temperature)
                        else:
                            out = _call_openai(cfg, model, system, user, temperature)
                        _record_usage(name, model, len(system) + len(user), True)
                        return out
                    except _RateLimited as e:
                        _record_usage(name, model, len(system) + len(user), False)
                        wait = min(max(e.wait, 2.0) * (attempt + 1), 90)
                        text = str(e).lower()
                        if "per day" in text or "perday" in text or ("quota" in text and attempt >= 1):
                            _disabled_until[name] = time.time() + 600
                            errors.append(f"{name}: daily quota exhausted ({str(e)[:120]})")
                            provider_dead = True
                            break
                        log.warning("LLM %s/%s rate limited, waiting %.0fs", name, model, wait)
                    except (_Transient, requests.Timeout, requests.ConnectionError) as e:
                        _record_usage(name, model, len(system) + len(user), False)
                        transient += 1
                        if transient >= 3:
                            errors.append(f"{name}/{model}: still unavailable after 3 tries ({str(e)[:160]})")
                            break
                        wait = (5, 15, 30)[transient - 1]
                        log.warning("LLM %s/%s temporarily unavailable, retrying in %ss", name, model, wait)
                    except _ModelMissing as e:
                        _record_usage(name, model, len(system) + len(user), False)
                        which = "SMART" if model == cfg["smart"] else "FAST"
                        errors.append(f"{name}: model '{model}' does not exist (retired?) — set {env_name.get(name, name.upper())}"
                                      f"_MODEL_{which} in .env to a current model ID")
                        break
                    except (LLMError, requests.RequestException) as e:
                        _record_usage(name, model, len(system) + len(user), False)
                        errors.append(f"{name}/{model}: {e}")
                        break
                time.sleep(wait)
            else:
                errors.append(f"{name}/{model}: still rate limited after retries")
    raise LLMError("All LLM providers failed: " + " | ".join(errors))


# --- JSON helpers ----------------------------------------------------------------------------------------
_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.I | re.M)


def extract_json(text: str):
    t = _FENCE.sub("", text.strip()).strip()
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        pass
    start = min([i for i in (t.find("{"), t.find("[")) if i >= 0], default=-1)
    if start < 0:
        raise ValueError("no JSON object in model output")
    end = max(t.rfind("}"), t.rfind("]"))
    return json.loads(t[start:end + 1])


def ask_json(task: str, prompt: str, schema: Type[T], tier: str = "smart", temperature: float = 0.2,
             use_cache: bool = True, system: str | None = None) -> T:
    """Ask for JSON matching ``schema``; retries with the validation error on bad output."""
    system = (system or "") + "\n" + SYSTEM_GUARDRAILS
    schema_hint = json.dumps(schema.model_json_schema(), ensure_ascii=False)
    user = f"{prompt}\n\nReturn ONLY a JSON object that validates against this JSON Schema:\n{schema_hint}"
    key = hashlib.sha256(f"{task}|{tier}|{system}|{user}|{','.join(available_providers())}".encode()).hexdigest()
    if use_cache and settings.llm_cache:
        hit = db.q1("SELECT response FROM llm_cache WHERE key=?", [key])
        if hit:
            try:
                return schema.model_validate(json.loads(hit["response"]))
            except (ValidationError, json.JSONDecodeError):
                pass
    last_err = None
    msg = user
    for _ in range(3):
        raw = complete(task, system, msg, tier=tier, temperature=temperature)
        try:
            data = extract_json(raw)
            if isinstance(data, list):  # some models return a bare list for list-shaped schemas
                fields = list(schema.model_fields)
                data = {fields[0]: data} if fields else data
            obj = schema.model_validate(coerce(schema, data))
            if use_cache and settings.llm_cache:
                db.ex("INSERT OR REPLACE INTO llm_cache(key,response,created_at) VALUES(?,?,?)",
                      [key, obj.model_dump_json(), db.now_iso()])
            return obj
        except (ValueError, ValidationError) as e:
            last_err = e
            msg = (f"{user}\n\nYour previous reply was not valid: {str(e)[:800]}\n"
                   f"Previous reply (truncated): {raw[:1500]}\nReturn corrected JSON only.")
    raise LLMError(f"{task}: model did not return valid JSON after retries: {last_err}")


# --- lenient coercion of model output ----------------------------------------------------------------------
# Real models return ids as numbers, scores as 4.5 or "high", labels capitalised, lists as a single string or null.
# Rather than burning a retry (and a free-tier request) on each of these, normalise them to the schema first.
# One malformed item inside a list is dropped instead of failing the whole batch.
_WORD_SCORES = {"none": 0, "very low": 1, "low": 2, "medium": 3, "moderate": 3, "high": 4, "very high": 5, "critical": 5}


def _norm_label(s) -> str:
    return re.sub(r"[\s\-]+", "_", str(s).strip().lower())


def _coerce_value(ann, v, metadata):
    origin, args = typing.get_origin(ann), typing.get_args(ann)
    if origin in (typing.Union, types.UnionType):
        if v is None:
            return None
        inner = [a for a in args if a is not type(None)]
        return _coerce_value(inner[0], v, metadata) if inner else v
    if isinstance(ann, type) and issubclass(ann, BaseModel):
        return coerce(ann, v) if isinstance(v, dict) else v
    if origin is list:
        if v is None:
            return []
        if not isinstance(v, list):
            v = [v]
        inner = args[0] if args else typing.Any
        items = [_coerce_value(inner, x, []) for x in v]
        if isinstance(inner, type) and issubclass(inner, BaseModel):
            good = []
            for x in items:
                try:
                    inner.model_validate(x)
                    good.append(x)
                except ValidationError:
                    log.info("dropped malformed %s item from model output", inner.__name__)
            return good if (good or not items) else items
        return items
    if origin is typing.Literal:
        if v in args:
            return v
        for a in args:
            if isinstance(a, str) and _norm_label(a) == _norm_label(v):
                return a
        return v
    if ann is str:
        if v is None:
            return ""
        if isinstance(v, (int, float, bool)):
            return str(v)
        if isinstance(v, list):
            return "; ".join(str(x) for x in v)
        if isinstance(v, dict):
            return json.dumps(v, ensure_ascii=False)
        return v
    if ann is int:
        lo = next((m.ge for m in metadata if hasattr(m, "ge")), None)
        hi = next((m.le for m in metadata if hasattr(m, "le")), None)
        if isinstance(v, str):
            w = v.strip().lower()
            v = _WORD_SCORES.get(w, w)
            m = re.search(r"-?\d+(\.\d+)?", str(v))
            v = float(m.group()) if m else v
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            x = int(round(float(v)))
            if lo is not None:
                x = max(x, lo)
            if hi is not None:
                x = min(x, hi)
            return x
        return v
    if ann is bool and isinstance(v, str):
        return v.strip().lower() in ("true", "yes", "y", "1")
    return v


def coerce(model: Type[BaseModel], data):
    if not isinstance(data, dict):
        return data
    lower = {str(k).lower(): k for k in data}
    out = dict(data)
    for name, f in model.model_fields.items():
        if name not in out and name.lower() in lower:          # "Signal_IDs" vs "signal_ids"
            out[name] = out.pop(lower[name.lower()])
        if name in out:
            out[name] = _coerce_value(f.annotation, out[name], f.metadata)
            if out[name] is None and not f.is_required():
                del out[name]
    return out


def clip(text: str | None, n: int) -> str:
    text = text or ""
    return text if len(text) <= n else text[:n] + " …"
