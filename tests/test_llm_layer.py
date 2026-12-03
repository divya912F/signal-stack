"""HTTP-level tests of the LLM client with mocked provider responses."""
import json

import pytest
from pydantic import BaseModel

from signalstack import config, llm


class Out(BaseModel):
    answer: str
    score: int


class Resp:
    def __init__(self, status, data=None, text=None, headers=None):
        self.status_code, self._data = status, data
        self.text = text if text is not None else json.dumps(data)
        self.headers = headers or {}

    def json(self):
        return self._data


@pytest.fixture()
def provider_env(env, monkeypatch):
    llm.set_override(None)
    monkeypatch.setenv("GEMINI_API_KEY", "k1")
    monkeypatch.setenv("GROQ_API_KEY", "k2")
    monkeypatch.setenv("LLM_PROVIDERS", "gemini,groq")
    monkeypatch.setenv("LLM_MIN_INTERVAL_SECONDS", "0")
    config.reload_settings()
    llm._disabled_until.clear()
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    yield
    config.reload_settings()


def test_gemini_json_and_thinking_level(provider_env, monkeypatch):
    sent = []

    def post(url, json=None, headers=None, timeout=None):
        sent.append((url, json))
        return Resp(200, {"candidates": [{"content": {"parts": [{"text": "thinking…", "thought": True},
                                                                 {"text": '```json\n{"answer": "ok", "score": "4"}\n```'}]}}]})
    monkeypatch.setattr(llm.requests, "post", post)
    out = llm.ask_json("t", "question", Out, use_cache=False)
    assert out.answer == "ok" and out.score == 4
    url, body = sent[0]
    assert "gemini-3.8-flash:generateContent" in url
    assert body["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "low"}
    assert "temperature" not in body["generationConfig"]


def test_invalid_json_is_retried_with_feedback(provider_env, monkeypatch):
    replies = iter(['{"answer": "x"}', '{"answer": "x", "score": 3}'])
    prompts = []

    def post(url, json=None, headers=None, timeout=None):
        prompts.append(json["contents"][0]["parts"][0]["text"])
        return Resp(200, {"candidates": [{"content": {"parts": [{"text": next(replies)}]}}]})
    monkeypatch.setattr(llm.requests, "post", post)
    out = llm.ask_json("t", "q", Out, use_cache=False)
    assert out.score == 3 and "not valid" in prompts[1]


def test_fallback_to_groq_on_daily_quota(provider_env, monkeypatch):
    def post(url, json=None, headers=None, timeout=None):
        if "googleapis" in url:
            return Resp(429, text="Quota exceeded: requests per day", headers={"retry-after": "1"})
        assert json["response_format"] == {"type": "json_object"}
        return Resp(200, {"choices": [{"message": {"content": '{"answer": "groq", "score": 5}'}}]})
    monkeypatch.setattr(llm.requests, "post", post)
    out = llm.ask_json("t", "q", Out, use_cache=False)
    assert out.answer == "groq"
    assert llm._disabled_until.get("gemini", 0) > 0


def test_no_provider_message(env, monkeypatch):
    llm.set_override(None)
    monkeypatch.setenv("LLM_PROVIDERS", "gemini")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    config.reload_settings()
    with pytest.raises(llm.LLMUnavailable):
        llm.complete("t", "s", "u")


def test_overloaded_model_is_retried_then_falls_back_to_lighter_model(provider_env, monkeypatch):
    calls = []

    def post(url, json=None, headers=None, timeout=None):
        calls.append(url)
        if "gemini-3.8-flash:" in url:
            return Resp(503, text='{"error": {"code": 503, "message": "high demand", "status": "UNAVAILABLE"}}')
        return Resp(200, {"candidates": [{"content": {"parts": [{"text": '{"answer": "lite", "score": 2}'}]}}]})
    monkeypatch.setattr(llm.requests, "post", post)
    out = llm.ask_json("t", "q", Out, use_cache=False)
    assert out.answer == "lite"
    assert sum("gemini-3.8-flash:" in u for u in calls) == 3, "transient errors are retried before switching"
    assert "gemini-3.5-flash-lite" in calls[-1]


def test_transient_error_recovers_on_retry(provider_env, monkeypatch):
    replies = iter([Resp(503, text="overloaded"),
                    Resp(200, {"candidates": [{"content": {"parts": [{"text": '{"answer": "ok", "score": 1}'}]}}]})])
    monkeypatch.setattr(llm.requests, "post", lambda *a, **k: next(replies))
    assert llm.ask_json("t", "q", Out, use_cache=False).answer == "ok"


def test_retired_model_gives_actionable_message(provider_env, monkeypatch):
    def post(url, json=None, headers=None, timeout=None):
        if "googleapis" in url:
            return Resp(503, text="overloaded")
        return Resp(404, text='{"error":{"message":"The model `x` does not exist","code":"model_not_found"}}')
    monkeypatch.setattr(llm.requests, "post", post)
    with pytest.raises(llm.LLMError) as e:
        llm.complete("t", "s", "u")
    msg = str(e.value)
    assert "GROQ_MODEL_SMART" in msg and "GROQ_MODEL_FAST" in msg and "still unavailable after 3 tries" in msg


def test_groq_defaults_are_current_models(provider_env, monkeypatch):
    monkeypatch.delenv("GROQ_MODEL_SMART", raising=False)
    monkeypatch.delenv("GROQ_MODEL_FAST", raising=False)
    config.reload_settings()
    seen = []

    def post(url, json=None, headers=None, timeout=None):
        if "googleapis" in url:
            return Resp(429, text="Quota exceeded: requests per day")
        seen.append(json)
        return Resp(200, {"choices": [{"message": {"content": '{"answer": "g", "score": 1}'}}]})
    monkeypatch.setattr(llm.requests, "post", post)
    llm.ask_json("t", "q", Out, use_cache=False)
    assert seen[0]["model"] == "openai/gpt-oss-120b" and seen[0]["reasoning_effort"] == "low"


def test_encoding_detection_without_consuming_response():
    from signalstack import fetch
    assert fetch._detect_encoding(b'<?xml version="1.0" encoding="ISO-8859-1"?><rss/>') == "ISO-8859-1"
    assert fetch._detect_encoding('<rss><title>Café — news</title></rss>'.encode("utf-8")) == "utf-8"
    assert fetch._detect_encoding(b'<html><head><meta charset="windows-1252"></head>') == "windows-1252"
