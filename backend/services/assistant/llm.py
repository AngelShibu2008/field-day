"""LLM provider abstraction, the Gemini implementation, rate limiting and usage logging.

The rest of the assistant talks to `LLMProvider`, never to the SDK, so tests use a scripted
fake and the app keeps working when Gemini is off or unavailable.

Messages are plain dicts:
  {"role": "user", "text": ...}
  {"role": "model", "text": ..., "function_calls": [...], "raw": <SDK Content or None>}
  {"role": "tool", "name": ..., "response": {...}}
A model turn keeps the SDK's own `Content` in `raw` and it is sent back unchanged; Gemini 3
models attach thought signatures to function-call parts that must be returned as given.
"""

import logging
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any, Protocol

from sqlalchemy.orm import Session

from ...config import get_settings
from ...models import LlmUsage, User

log = logging.getLogger(__name__)


class AssistantUnavailable(Exception):
    def __init__(self, message: str, status_code: int = 503):
        super().__init__(message)
        self.status_code = status_code


@dataclass
class FunctionCall:
    name: str
    args: dict[str, Any]
    id: str | None = None


@dataclass
class LLMReply:
    text: str
    function_calls: list[FunctionCall] = field(default_factory=list)
    prompt_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    raw: Any = None


class LLMProvider(Protocol):
    model: str

    def generate(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        json_schema: dict[str, Any] | None = None,
    ) -> LLMReply: ...


class GeminiProvider:
    def __init__(self, api_key: str, model: str, timeout_seconds: float):
        from google import genai
        from google.genai import types

        self.model = model
        self._types = types
        self._client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=int(timeout_seconds * 1000)))

    def _contents(self, messages: list[dict[str, Any]]) -> list[Any]:
        t = self._types
        contents: list[Any] = []
        pending_tool_parts: list[Any] = []

        def flush() -> None:
            if pending_tool_parts:
                contents.append(t.Content(role="user", parts=list(pending_tool_parts)))
                pending_tool_parts.clear()

        for m in messages:
            if m["role"] == "tool":
                pending_tool_parts.append(t.Part.from_function_response(name=m["name"], response=m["response"]))
                continue
            flush()
            if m["role"] == "model" and m.get("raw") is not None:
                contents.append(m["raw"])
            else:
                role = "model" if m["role"] == "model" else "user"
                contents.append(t.Content(role=role, parts=[t.Part.from_text(text=m.get("text") or "")]))
        flush()
        return contents

    def generate(self, *, system, messages, tools=None, json_schema=None) -> LLMReply:
        from google.genai import errors

        t = self._types
        config = t.GenerateContentConfig(
            system_instruction=system,
            temperature=0.2,
            automatic_function_calling=t.AutomaticFunctionCallingConfig(disable=True),
        )
        if tools:
            config.tools = [t.Tool(function_declarations=[
                t.FunctionDeclaration(name=x["name"], description=x["description"], parameters_json_schema=x["parameters"])
                for x in tools
            ])]
        if json_schema:
            config.response_mime_type = "application/json"
            config.response_json_schema = json_schema
        try:
            resp = self._client.models.generate_content(model=self.model, contents=self._contents(messages), config=config)
        except errors.APIError as exc:
            status = 429 if exc.code == 429 else 503
            detail = (exc.message or "")[:160]
            raise AssistantUnavailable(f"Gemini returned {exc.code}: {detail}", status) from None
        except Exception as exc:  # timeouts and transport errors surface as various httpx types
            raise AssistantUnavailable(f"Gemini request failed ({type(exc).__name__})") from None

        content = resp.candidates[0].content if resp.candidates else None
        parts = (content.parts if content else None) or []
        text = "".join(p.text for p in parts if getattr(p, "text", None) and not getattr(p, "thought", False))
        calls = [FunctionCall(p.function_call.name, dict(p.function_call.args or {}), p.function_call.id)
                 for p in parts if getattr(p, "function_call", None)]
        usage = resp.usage_metadata
        return LLMReply(
            text=text,
            function_calls=calls,
            prompt_tokens=(usage.prompt_token_count or 0) if usage else 0,
            output_tokens=(usage.candidates_token_count or 0) if usage else 0,
            total_tokens=(usage.total_token_count or 0) if usage else 0,
            raw=content,
        )


_override: LLMProvider | None = None
_cached: GeminiProvider | None = None


def set_provider(provider: LLMProvider | None) -> None:
    """Dependency-injection seam for tests."""
    global _override
    _override = provider


def get_provider() -> LLMProvider:
    global _cached
    if _override is not None:
        return _override
    s = get_settings()
    if not s.gemini_active:
        raise AssistantUnavailable("The assistant is off: set GEMINI_API_KEY (and GEMINI_ENABLED=true) on the server.")
    if _cached is None or _cached.model != s.gemini_model:
        _cached = GeminiProvider(s.gemini_api_key, s.gemini_model, s.gemini_timeout_seconds)
    return _cached


def available() -> bool:
    return _override is not None or get_settings().gemini_active


# ── Rate limiting and usage ────────────────────────────────────────────────


class RateLimiter:
    """Sliding one-minute window per user, in process memory."""

    def __init__(self) -> None:
        self._hits: dict[int, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, user_id: int, per_minute: int | None = None) -> None:
        limit = per_minute or get_settings().assistant_rate_limit_per_minute
        now = time.monotonic()
        with self._lock:
            hits = self._hits[user_id]
            while hits and now - hits[0] > 60:
                hits.popleft()
            if len(hits) >= limit:
                raise AssistantUnavailable(f"Too many assistant requests. Try again in {int(60 - (now - hits[0])) + 1} s.", 429)
            hits.append(now)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


limiter = RateLimiter()


def call(db: Session, user: User, purpose: str, **kwargs: Any) -> LLMReply:
    """One model call, logged to `llm_usage` whether it succeeds or not."""
    provider = get_provider()
    t0 = time.perf_counter()
    try:
        reply = provider.generate(**kwargs)
    except AssistantUnavailable as exc:
        db.add(LlmUsage(user_id=user.id, purpose=purpose, model=provider.model, status="error", error=str(exc)[:500],
                        latency_ms=(time.perf_counter() - t0) * 1000))
        db.commit()
        raise
    db.add(LlmUsage(
        user_id=user.id, purpose=purpose, model=provider.model, status="ok",
        prompt_tokens=reply.prompt_tokens, output_tokens=reply.output_tokens, total_tokens=reply.total_tokens,
        latency_ms=(time.perf_counter() - t0) * 1000,
    ))
    db.commit()
    return reply


def schema_for(model_cls: Any) -> dict[str, Any]:
    """Pydantic JSON schema with $refs inlined and Optional[X] collapsed to X.

    Keeps declarations within the JSON-Schema subset Gemini accepts for tools and structured
    output; optional fields are simply not listed as required.
    """
    schema = model_cls.model_json_schema()
    defs = schema.pop("$defs", {})

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                return walk(dict(defs[node["$ref"].split("/")[-1]]))
            if "anyOf" in node:
                options = [o for o in node["anyOf"] if o.get("type") != "null"]
                if len(options) == 1:
                    merged = {k: v for k, v in node.items() if k not in ("anyOf", "default")}
                    merged.update(options[0])
                    return walk(merged)
            return {k: walk(v) for k, v in node.items() if k not in ("title", "default")}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    return walk(schema)
