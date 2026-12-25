"""One client for the local AI: any OpenAI-compatible chat endpoint (LiteLLM, llama.cpp, Ollama, vLLM)."""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Set, Tuple

# Endpoints that turned down `response_format`: asked without it from then on.
_NO_JSON_MODE: Set[Tuple[str, str]] = set()


def chat(base: str, model: str, api_key: str, messages: List[Dict[str, str]], max_tokens: int = 1000,
         timeout: int = 180, json_mode: bool = True) -> Tuple[bool, str]:
    """(True, the reply), or (False, why) when the AI could not be reached or
    did not answer: an outage, a model still loading, a rate limit. With
    `json_mode` the endpoint is asked for a JSON object; one that does not
    know the option is asked again without it. Safe to call from a thread."""
    import requests

    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    body: Dict[str, Any] = {"model": model, "temperature": 0, "max_tokens": max_tokens, "messages": messages}
    wants_json = json_mode and (base, model) not in _NO_JSON_MODE
    if wants_json:
        body["response_format"] = {"type": "json_object"}
    url = f"{base.rstrip('/')}/chat/completions"
    try:
        response = requests.post(url, headers=headers, json=body, timeout=timeout)
        if wants_json and response.status_code in (400, 404, 415, 422):
            _NO_JSON_MODE.add((base, model))
            body.pop("response_format")
            response = requests.post(url, headers=headers, json=body, timeout=timeout)
    except requests.exceptions.RequestException as exc:
        return False, type(exc).__name__
    if response.status_code != 200:
        return False, f"HTTP {response.status_code}"
    try:
        return True, str(response.json()["choices"][0]["message"]["content"] or "")
    except (ValueError, KeyError, IndexError, TypeError):
        return False, "the reply was not a chat completion"


def json_object(text: str, key: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """The first JSON object in a reply (after any reasoning or code fence);
    with `key`, the first one that has it."""
    decoder = json.JSONDecoder()
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.DOTALL)
    for match in re.finditer(r"\{", text):
        try:
            value, _ = decoder.raw_decode(text, match.start())
        except ValueError:
            continue
        if isinstance(value, dict) and (key is None or key in value):
            return value
    return None
