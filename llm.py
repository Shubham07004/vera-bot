"""Tiny provider-agnostic LLM client (stdlib only, no SDK needed).

Configure with environment variables:
  LLM_PROVIDER = anthropic | openai | gemini | deepseek | groq | openrouter   (default: anthropic)
  LLM_API_KEY  = your key                                                    (empty => bot runs in rule-based mode)
  LLM_MODEL    = optional model override

If no key is set, `available()` is False and the bot uses its deterministic
template composer, so the server always works.
"""
import json
import os
import urllib.error
import urllib.request

PROVIDER = os.getenv("LLM_PROVIDER", "anthropic").lower()
API_KEY = os.getenv("LLM_API_KEY", "").strip()

_DEFAULT_MODELS = {
    "anthropic": "claude-sonnet-5-5",
    "openai": "gpt-4o-mini",
    "gemini": "gemini-3.5-flash",   # stable; gemini-2.0-flash is shut down. Newer: gemini-3.6-flash / gemini-3.7-flash
    "deepseek": "deepseek-chat",
    "groq": "openai/gpt-oss-120b",   # llama-3.3-70b / llama-3.1-8b were shut down on Groq (Aug 2026)
    "openrouter": "anthropic/claude-sonnet-4.5",
}
_OPENAI_COMPAT = {
    "openai": "https://api.openai.com/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
    "deepseek": "https://api.deepseek.com/v1",
    "groq": "https://api.groq.com/openai/v1",
    "openrouter": "https://openrouter.ai/api/v1",
}
MODEL = os.getenv("LLM_MODEL", "").strip() or _DEFAULT_MODELS.get(PROVIDER, "")


def available() -> bool:
    return bool(API_KEY)


def _post(url: str, headers: dict, body: dict, timeout: float) -> dict:
    data = json.dumps(body).encode("utf-8")
    # Some providers (Groq via Cloudflare) answer 403 to Python's default "Python-urllib" User-Agent.
    headers = {"User-Agent": "Mozilla/5.0 (compatible; vera-bot/1.0)", **headers}
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def complete(system: str, user: str, max_tokens: int = 800, timeout: float = 20.0) -> str:
    """Return the model's text. Raises on any failure (callers fall back)."""
    if not available():
        raise RuntimeError("no LLM key configured")

    if PROVIDER == "anthropic":
        url = "https://api.anthropic.com/v1/messages"
        headers = {"Content-Type": "application/json", "x-api-key": API_KEY,
                   "anthropic-version": "2023-06-01"}
        body = {"model": MODEL, "max_tokens": max_tokens, "temperature": 0,
                "system": system, "messages": [{"role": "user", "content": user}]}
        try:
            out = _post(url, headers, body, timeout)
        except urllib.error.HTTPError as e:
            # some newer models reject `temperature`; retry once without it
            if e.code == 400:
                body.pop("temperature", None)
                out = _post(url, headers, body, timeout)
            else:
                raise
        return "".join(b.get("text", "") for b in out.get("content", []) if b.get("type") == "text")

    base = _OPENAI_COMPAT.get(PROVIDER)
    if not base:
        raise RuntimeError(f"unsupported provider {PROVIDER}")
    url = base + "/chat/completions"
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {API_KEY}"}
    body = {"model": MODEL, "temperature": 0, "max_tokens": max_tokens,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}]}
    if PROVIDER in ("gemini", "groq"):
        # Reasoning models (Gemini 2.5/3, Groq gpt-oss) "think" first and thinking tokens count against max_tokens -> give headroom, keep thinking low.
        body["max_tokens"] = max(max_tokens, 2048)
        body["reasoning_effort"] = "low"
    try:
        out = _post(url, headers, body, timeout)
    except urllib.error.HTTPError as e:
        if e.code == 400 and "reasoning_effort" in body:      # model/endpoint rejected the knob: retry without it
            body.pop("reasoning_effort", None)
            out = _post(url, headers, body, timeout)
        else:
            raise
    text = out["choices"][0]["message"].get("content") or ""
    if not text.strip():
        raise RuntimeError("empty completion")              # caller falls back to the template message
    return text


def extract_json(text: str) -> dict:
    """Pull the first JSON object out of a model response (handles ``` fences)."""
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("no JSON object in LLM output")
    return json.loads(text[start:end + 1])
