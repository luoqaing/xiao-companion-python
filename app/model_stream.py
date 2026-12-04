"""OpenAI-compatible chat-completion SSE adapter with a strict terminal boundary."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from collections.abc import Iterator

from .core import AppError, MODEL_POLICY
from .integrations import _https


def _event_data(lines: list[str]) -> str | None:
    values = [line[5:].lstrip() for line in lines if line.startswith("data:")]
    return "\n".join(values) if values else None


def stream_chat(question: str, evidence: str, history: list[dict], *,
                endpoint: str | None = None, key: str | None = None,
                model: str | None = None, opener=None, policy: str | None = None,
                on_usage=None) -> Iterator[str]:
    endpoint = _https(endpoint or os.getenv("LLM_API_URL", ""), "LLM_API_URL")
    key = key or os.getenv("LLM_API_KEY", "")
    model = model or os.getenv("LLM_MODEL", "")
    if not key or not model:
        raise AppError(500, "MODEL_CONFIG_INVALID", "模型配置不完整")
    prior = [
        {"role": item["role"], "content": item["content"]}
        for item in history
        if item.get("role") in ("user", "assistant") and isinstance(item.get("content"), str)
    ]
    payload = json.dumps({
        "model": model, "stream": True, "stream_options": {"include_usage": True},
        "temperature": 0.2, "max_tokens": 1024,
        "messages": [{"role": "system", "content": policy or MODEL_POLICY}, *prior,
                     {"role": "user", "content": f"当前问题：{question}\n\n当前可用证据：\n{evidence or '无'}"}],
    }, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        endpoint, data=payload,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                 "Accept": "text/event-stream"}, method="POST",
    )
    done = False
    emitted = False
    event_lines: list[str] = []
    try:
        with (opener or urllib.request.urlopen)(request, timeout=45) as response:
            for raw in response:
                line = raw.decode("utf-8").rstrip("\r\n")
                if line:
                    event_lines.append(line)
                    continue
                data = _event_data(event_lines)
                event_lines.clear()
                if not data:
                    continue
                if data == "[DONE]":
                    done = True
                    break
                chunk = json.loads(data)
                if not isinstance(chunk, dict):
                    raise ValueError("invalid event")
                if chunk.get("error"):
                    raise AppError(502, "MODEL_UNAVAILABLE", "模型流式调用失败")
                usage=chunk.get("usage")
                if on_usage and isinstance(usage,dict) and isinstance(usage.get("total_tokens"),int):
                    on_usage(usage["total_tokens"])
                choices = chunk.get("choices", [])
                if not choices:
                    continue
                delta = choices[0].get("delta", {}).get("content")
                if isinstance(delta, str) and delta:
                    emitted = True
                    yield delta
            if _event_data(event_lines) == "[DONE]":
                done = True
    except AppError:
        raise
    except (urllib.error.URLError, UnicodeDecodeError, ValueError, KeyError, TypeError) as error:
        raise AppError(502, "MODEL_UNAVAILABLE", "模型流式调用失败") from error
    if not done or not emitted:
        raise AppError(502, "MODEL_STREAM_INCOMPLETE", "模型流式响应未正常结束")
