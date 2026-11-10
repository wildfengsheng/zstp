#!/usr/bin/env python3
"""
Shared LLM client for report-generation scripts.
Supports local ollama and OpenAI-compatible APIs (e.g. dashscope qwen-plus).

Configuration precedence:
1. Function arguments
2. Environment variables: OLLAMA_MODEL, OLLAMA_URL, OPENAI_API_KEY, OPENAI_BASE_URL, REPORT_MODEL
3. Sensible defaults
"""

import os
import time
import json
import re
from typing import Optional

import requests
from openai import OpenAI
from json_repair import loads as repair_loads

DEFAULT_OLLAMA_URL = "http://localhost:11434/api/generate"
DEFAULT_OLLAMA_MODEL = "gemma4:12b-mlx"
DEFAULT_API_MODEL = "qwen-plus"
DEFAULT_API_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"


def _extract_json(text: str):
    """Best-effort JSON extraction from LLM output."""
    text = text.strip()
    if text.startswith("```"):
        lines = text.split("\n")
        text = "\n".join(lines[1:-1]).strip()
        if text.startswith("json"):
            text = text[4:].strip()
    try:
        return repair_loads(text)
    except Exception:
        pass
    try:
        return json.loads(text, strict=False)
    except Exception:
        pass
    m = re.search(r"(\{.*\}|\[.*\])", text, re.DOTALL)
    if m:
        try:
            return repair_loads(m.group(1))
        except Exception:
            pass
    raise ValueError(f"Cannot extract JSON from: {repr(text[:500])}")


def _ollama_generate(
    prompt: str,
    model: str,
    url: str,
    num_predict: int = 16000,
    temperature: float = 0.3,
    timeout: int = 600,
    retries: int = 2,
) -> str:
    for attempt in range(retries + 1):
        resp = requests.post(
            url,
            json={
                "model": model,
                "prompt": prompt,
                "stream": False,
                "options": {
                    "temperature": temperature,
                    "num_predict": num_predict,
                },
            },
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        text = data.get("response", "").strip()
        if not text and data.get("thinking"):
            text = data.get("thinking", "").strip()
        if text:
            return text
        time.sleep(1)
    raise RuntimeError("ollama returned empty response after retries")


def _api_generate(
    prompt: str,
    model: str,
    api_key: str,
    base_url: str,
    max_tokens: int = 8000,
    temperature: float = 0.3,
    retries: int = 2,
    search: bool = False,
) -> str:
    client = OpenAI(api_key=api_key, base_url=base_url)
    last_error = None
    for attempt in range(retries + 1):
        try:
            kwargs = dict(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=max_tokens,
                temperature=temperature,
            )
            if search:
                kwargs["extra_body"] = {"enable_search": True}
            resp = client.chat.completions.create(**kwargs)
            return resp.choices[0].message.content.strip()
        except Exception as e:
            last_error = e
            time.sleep(1)
    raise RuntimeError(f"API generation failed after retries: {last_error}")


def generate_text(
    prompt: str,
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    model: Optional[str] = None,
    temperature: float = 0.3,
    max_tokens: int = 8000,
    num_predict: int = 16000,
    timeout: int = 600,
    retries: int = 2,
    search: bool = False,
) -> str:
    """Generate text using API if key is available, otherwise fall back to ollama."""
    api_key = api_key or os.environ.get("QWEN_API_KEY") or os.environ.get("OPENAI_API_KEY")
    base_url = base_url or os.environ.get("QWEN_BASE_URL") or os.environ.get("OPENAI_BASE_URL", DEFAULT_API_BASE_URL)
    model = model or os.environ.get("REPORT_MODEL")

    if api_key:
        model = model or DEFAULT_API_MODEL
        return _api_generate(
            prompt=prompt,
            model=model,
            api_key=api_key,
            base_url=base_url,
            max_tokens=max_tokens,
            temperature=temperature,
            retries=retries,
            search=search,
        )

    # Fallback to ollama
    model = model or os.environ.get("OLLAMA_MODEL", DEFAULT_OLLAMA_MODEL)
    url = os.environ.get("OLLAMA_URL", DEFAULT_OLLAMA_URL)
    return _ollama_generate(
        prompt=prompt,
        model=model,
        url=url,
        num_predict=num_predict,
        temperature=temperature,
        timeout=timeout,
        retries=retries,
    )


def generate_json(
    prompt: str,
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    model: Optional[str] = None,
    temperature: float = 0.3,
    max_tokens: int = 8000,
    num_predict: int = 16000,
    timeout: int = 600,
    retries: int = 2,
    search: bool = False,
):
    """Generate and parse JSON from LLM output."""
    text = generate_text(
        prompt=prompt,
        api_key=api_key,
        base_url=base_url,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
        num_predict=num_predict,
        timeout=timeout,
        retries=retries,
        search=search,
    )
    return _extract_json(text)


if __name__ == "__main__":
    # Simple smoke test
    print(generate_text("你好，请用一句话介绍自己。", model="qwen2.5:7b"))
