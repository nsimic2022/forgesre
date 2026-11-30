"""LLM providers. ForgeSRE never imports a cloud SDK as a hard dependency."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import threading
from collections.abc import AsyncGenerator
from typing import Any, Protocol

import httpx

from rca.sanitize import sanitize
from rca.specialists import writer_payload

SHELLISH = ("sudo ", "rm -", "ssh ", "docker ", "iptables", "mkfs", "dd if=", "systemctl ", "reboot")
STREAM_CONNECT_TIMEOUT = 5.0


def _run_sync(awaitable: Any) -> Any:
    """Run a coroutine from sync ForgeRCA / pytest. A live loop uses a worker thread."""
    if not inspect.isawaitable(awaitable):
        return awaitable
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(awaitable)
    box: dict[str, Any] = {}

    def _worker() -> None:
        try:
            box["value"] = asyncio.run(awaitable)
        except Exception as exc:
            box["error"] = exc

    worker = threading.Thread(target=_worker, name="rca-llm-sync")
    worker.start()
    worker.join()
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _sse_parts(line: str) -> tuple[str | None, str | None]:
    """One SSE line → (reasoning text, answer text). ("[DONE]", None) at the end; (None, None) to skip."""
    text = (line or "").strip()
    if not text.startswith("data:"):
        return None, None
    data = text[5:].strip()
    if data == "[DONE]":
        return "[DONE]", None
    try:
        payload = json.loads(data)
    except json.JSONDecodeError:
        return None, None
    choice = (payload.get("choices") or [{}])[0] if isinstance(payload, dict) else {}
    delta = choice.get("delta") if isinstance(choice, dict) and isinstance(choice.get("delta"), dict) else {}
    return (str(delta.get("reasoning_content") or "") or None, str(delta.get("content") or "") or None)


def _sse_token(line: str) -> str | None:
    """One OpenAI-compatible SSE line → token text, ``[DONE]``, or None."""
    text = (line or "").strip()
    if not text.startswith("data:"):
        return None
    data = text[5:].strip()
    if data == "[DONE]":
        return "[DONE]"
    if not data:
        return None
    try:
        payload = json.loads(data)
    except json.JSONDecodeError:
        return data
    choice = (payload.get("choices") or [{}])[0]
    if not isinstance(choice, dict):
        return None
    delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
    content = delta.get("content") or delta.get("reasoning_content") or ""
    if content:
        return str(content)
    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    text_out = message.get("content") or choice.get("text") or ""
    return str(text_out) if text_out else None


class LLMProvider(Protocol):
    def get_name(self) -> str: ...
    def get_model(self) -> str: ...
    def complete_json(self, system: str, user: str) -> dict[str, Any] | None: ...


class NullLLM:
    last_error = ""
    last_raw = ""
    last_ms = 0

    def get_name(self) -> str:
        return "none"

    def get_model(self) -> str:
        return ""

    def complete_json(self, system: str, user: str, max_tokens: int = 512) -> dict[str, Any] | None:
        return None


class OpenAICompatibleLLM:
    last_raw = ""
    last_ms = 0

    def __init__(self, url: str, model: str = "local", timeout: float = 180.0, *, api_key: str = "",
                 key_header: str = "Authorization", name: str = "openai-compatible", thinking: bool = False,
                 verify: Any = True) -> None:
        self.url = url.rstrip("/")
        self.model = model
        self.timeout = timeout
        # Thinking models (Qwen3): off by default, a small CPU model can spend its whole budget thinking.
        self.thinking = thinking
        self.last_error = ""
        self.last_thinking = ""
        self.name = name
        # Cloud providers: OpenAI-style "Authorization: Bearer", Azure OpenAI "api-key". Never logged.
        self._headers = {} if not api_key else {key_header: f"Bearer {api_key}" if key_header == "Authorization" else api_key}
        # A model server elsewhere in the network may use a private CA (path to a PEM bundle).
        self._verify = verify

    def get_name(self) -> str:
        return self.name

    def get_model(self) -> str:
        return self.model

    def _endpoint(self) -> str:
        endpoint = self.url
        if "/chat/completions" not in endpoint:  # Azure URLs carry ?api-version= after it
            endpoint = endpoint + "/chat/completions"
        return endpoint

    def _http_timeout(self, *, connect: float = 10.0) -> httpx.Timeout:
        total = max(1.0, float(self.timeout or 180.0))
        return httpx.Timeout(total, connect=min(connect, total))

    async def _resolve_model(self, client: httpx.AsyncClient) -> str:
        configured = (self.model or "local").strip() or "local"
        if configured not in {"local", "default"}:
            return configured
        try:
            response = await client.get(self.url.rstrip("/") + "/models")
            response.raise_for_status()
            rows = response.json().get("data") or []
            if rows and rows[0].get("id"):
                return str(rows[0]["id"])
        except Exception:
            pass
        return configured

    async def complete_json_async(self, system: str, user: str, max_tokens: int = 512) -> dict[str, Any] | None:
        """One chat completion parsed as JSON. ``last_raw``, ``last_ms`` and ``last_error`` say what
        came back and how long it took, so ForgeSRE can show the exact exchange."""
        import time

        self.last_error = ""
        self.last_raw = ""
        started = time.monotonic()
        endpoint = self._endpoint()
        try:
            async with httpx.AsyncClient(timeout=self._http_timeout(), headers=self._headers, verify=self._verify) as client:
                model = await self._resolve_model(client)
                last_why = ""
                # Say whether the model may think first (Qwen3 thinks by default, which on CPU can use
                # the whole token budget). Servers or templates that refuse the kwarg (400) get a plain body.
                for extra in self._body_variants():
                    payload = {
                        "model": model,
                        "messages": [
                            {"role": "system", "content": system},
                            {"role": "user", "content": user},
                        ],
                        "temperature": 0.1,
                        "max_tokens": max_tokens,
                    }
                    payload.update(extra)
                    response = await client.post(endpoint, json=payload)
                    if response.status_code in {400, 404, 422}:
                        last_why = f"HTTP {response.status_code}"
                        continue
                    response.raise_for_status()
                    choice = (response.json().get("choices") or [{}])[0]
                    message = choice.get("message") or {}
                    content = message.get("content") or message.get("reasoning_content") or choice.get("text") or ""
                    self.last_raw = str(content)[:20000]
                    self.last_ms = int((time.monotonic() - started) * 1000)
                    parsed = extract_json(content)
                    if parsed:
                        self.model = model
                        return parsed
                    last_why = "LLM returned text that was not JSON"
                self.last_error = last_why or "LLM unreachable"
                self.last_ms = int((time.monotonic() - started) * 1000)
                return None
        except Exception as exc:
            self.last_error = str(exc)[:200]
            self.last_ms = int((time.monotonic() - started) * 1000)
            return None

    def complete_json(self, system: str, user: str, max_tokens: int = 512) -> dict[str, Any] | None:
        return _run_sync(self.complete_json_async(system, user, max_tokens))

    def _body_variants(self) -> tuple[dict[str, Any], ...]:
        return ({"chat_template_kwargs": {"enable_thinking": bool(self.thinking)}}, {})

    async def complete_json_stream_async(self, system: str, user: str, max_tokens: int = 512,
                                         on_progress: Any = None) -> dict[str, Any] | None:
        """Like complete_json, but streamed so a caller can show what is happening.

        ``on_progress(phase, thinking, answer)`` is called about once a second with phase "waiting"
        (prompt is being read, no token yet), "thinking" or "writing", and the text so far. The whole
        call is cut at ``timeout`` seconds (not per token), and last_error then says which phase it
        was in. ``last_thinking`` keeps the model's reasoning (reasoning_content or <think>…</think>).
        """
        import time

        self.last_error, self.last_raw, self.last_thinking = "", "", ""
        started = time.monotonic()
        deadline = started + max(1.0, float(self.timeout or 180.0))
        phase, thinking, answer = "waiting", "", ""
        last_note = 0.0

        def note(force: bool = False) -> None:
            nonlocal last_note
            now = time.monotonic()
            if on_progress is not None and (force or now - last_note >= 1.0):
                last_note = now
                try:
                    on_progress(phase, thinking, answer)
                except Exception:  # progress is best effort, never breaks the answer
                    pass

        note(force=True)
        try:
            async with httpx.AsyncClient(timeout=self._http_timeout(connect=STREAM_CONNECT_TIMEOUT), headers=self._headers, verify=self._verify) as client:
                model = await self._resolve_model(client)
                for extra in self._body_variants():
                    payload = {"model": model, "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                               "temperature": 0.1, "max_tokens": max_tokens, "stream": True, **extra}
                    async with client.stream("POST", self._endpoint(), json=payload) as response:
                        if response.status_code in {400, 404, 422}:
                            self.last_error = f"HTTP {response.status_code}"
                            continue
                        response.raise_for_status()
                        async for line in response.aiter_lines():
                            if time.monotonic() > deadline:
                                raise TimeoutError(f"no complete answer within {int(self.timeout)} s (the model was still {phase})")
                            reason, text = _sse_parts(line)
                            if reason is None and text is None:
                                continue
                            if reason == "[DONE]":
                                break
                            if reason:
                                thinking += reason
                                phase = "thinking"
                            if text:
                                answer += text
                                # inline <think> blocks (templates without reasoning_content)
                                phase = "thinking" if "<think>" in answer and "</think>" not in answer else "writing"
                            note()
                    break
                else:
                    self.last_ms = int((time.monotonic() - started) * 1000)
                    self.last_error = self.last_error or "LLM unreachable"
                    return None
            if "<think>" in answer:
                inner, _, rest = answer.partition("<think>")[2].partition("</think>")
                thinking, answer = (thinking + inner).strip(), rest
            self.model = model
            self.last_thinking = thinking.strip()[:20000]
            self.last_raw = answer.strip()[:20000]
            self.last_ms = int((time.monotonic() - started) * 1000)
            phase = "checking"
            note(force=True)
            parsed = extract_json(answer)
            if not parsed:
                self.last_error = "the model ran out of tokens while thinking" if thinking and not answer.strip() else "LLM returned text that was not JSON"
            return parsed
        except Exception as exc:
            self.last_error = str(exc)[:200] or type(exc).__name__
            self.last_thinking = thinking.strip()[:20000]
            self.last_raw = answer.strip()[:20000]
            self.last_ms = int((time.monotonic() - started) * 1000)
            return None

    def complete_json_stream(self, system: str, user: str, max_tokens: int = 512, on_progress: Any = None) -> dict[str, Any] | None:
        return _run_sync(self.complete_json_stream_async(system, user, max_tokens, on_progress))


    async def stream_completion(self, system: str, user: str) -> AsyncGenerator[str, None]:
        """Token-by-token SSE from llama.cpp / OpenAI-compatible ``stream: true``."""
        self.last_error = ""
        endpoint = self._endpoint()
        payload = {
            "model": (self.model or "local").strip() or "local",
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0.1,
            "max_tokens": 512,
            "stream": True,
        }
        try:
            async with httpx.AsyncClient(timeout=self._http_timeout(connect=STREAM_CONNECT_TIMEOUT), headers=self._headers, verify=self._verify) as client:
                payload["model"] = await self._resolve_model(client)
                async with client.stream("POST", endpoint, json=payload) as response:
                    if response.status_code != 200:
                        self.last_error = f"HTTP {response.status_code}"
                        return
                    async for line in response.aiter_lines():
                        token = _sse_token(line)
                        if token is None:
                            continue
                        if token == "[DONE]":
                            break
                        yield token
        except httpx.RequestError as exc:
            self.last_error = str(exc)[:200]
            return



class AnthropicLLM:
    """Anthropic Messages API (paid cloud model). Same interface as OpenAICompatibleLLM."""

    last_raw = ""
    last_ms = 0

    def __init__(self, api_key: str, model: str, timeout: float = 120.0, url: str = "https://api.anthropic.com/v1") -> None:
        self.url = (url or "https://api.anthropic.com/v1").rstrip("/")
        self.model = model
        self.timeout = timeout
        self.last_error = ""
        self._key = api_key

    def get_name(self) -> str:
        return "anthropic"

    def get_model(self) -> str:
        return self.model

    def complete_json(self, system: str, user: str, max_tokens: int = 512) -> dict[str, Any] | None:
        import time

        self.last_error = ""
        self.last_raw = ""
        started = time.monotonic()
        try:
            response = httpx.post(
                f"{self.url}/messages",
                headers={"x-api-key": self._key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                json={"model": self.model, "max_tokens": max_tokens, "temperature": 0.1, "system": system,
                      "messages": [{"role": "user", "content": user}]},
                timeout=httpx.Timeout(max(1.0, float(self.timeout)), connect=10.0),
            )
            self.last_ms = int((time.monotonic() - started) * 1000)
            if response.status_code >= 400:
                self.last_error = f"HTTP {response.status_code}: {response.text[:200]}"
                return None
            blocks = response.json().get("content") or []
            content = "".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text")
            self.last_raw = content[:20000]
            parsed = extract_json(content)
            if not parsed:
                self.last_error = "the model returned text that was not JSON"
            return parsed
        except Exception as exc:  # noqa: BLE001 — network errors become last_error, never a crash
            self.last_error = str(exc)[:200]
            self.last_ms = int((time.monotonic() - started) * 1000)
            return None


def make_provider(url: str | None, model: str = "local", timeout: float = 180.0, thinking: bool = False, *,
                  api_key: str = "", verify: Any = True) -> LLMProvider:
    """The local model (bundled or on another server). ``api_key`` goes out as a Bearer token, never logged."""
    if not url:
        return NullLLM()
    return OpenAICompatibleLLM(url, model=model, timeout=timeout, thinking=thinking, api_key=api_key, verify=verify)


def extract_json(text: str) -> dict[str, Any] | None:
    text = (text or "").strip()
    if not text:
        return None
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fence:
        text = fence.group(1)
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        pass
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


# LLM rewrite only. Builtin ForgeRCA keeps full evidence in the incident result.
# 12000 chars was ~3–6k tokens (CPU 4B prefill of ~6000 tok ≈ 4 min, then cancel).
PROMPT_CONTEXT_MAX_CHARS = 5000
_MAX_FACTS = 12
_MAX_METRICS = 12
_MAX_LOGS = 8
_MAX_LOG_CHARS = 160
_MAX_ANOMALIES = 8
_MAX_HYPOTHESES = 5
_MAX_LIMITATIONS = 8
_UNIX_TS_MIN = 1_000_000_000  # Prom sample timestamps, not CPU/mem percents


def prompt_specialists(brief: dict[str, Any], incident: dict[str, Any] | None = None) -> str:
    """Writer user message: four specialist briefs, no Prom/Loki dump."""
    cap = PROMPT_CONTEXT_MAX_CHARS
    raw = json.dumps(writer_payload(brief, incident), default=str, ensure_ascii=False)
    return raw if len(raw) <= cap else raw[:cap]


def invented_numbers(text: str, allowed_text: str) -> bool:
    """True when prose contains a number that is not in the specialist facts."""
    extra = _number_set(text) - _number_set(allowed_text)
    return bool(extra)


def prompt_context(
    context: dict[str, Any],
    *,
    facts: list[dict[str, Any]] | None = None,
    hypotheses: list[dict[str, Any]] | None = None,
    draft: dict[str, Any] | None = None,
    max_chars: int | None = None,
) -> str:
    """Compact, sanitized JSON for the LLM user message — not a Prom/Loki dump.

    Builtin investigation still stores full facts, anomalies, evidence IDs, and
    PromQL on the incident. This string is only what ``complete_json`` sees.
    """
    cap = PROMPT_CONTEXT_MAX_CHARS if max_chars is None else max(500, int(max_chars))
    cleaned = sanitize(context if isinstance(context, dict) else {})
    payload = _rewrite_payload(
        cleaned,
        facts=facts,
        hypotheses=hypotheses,
        draft=draft,
    )
    payload = drop_prom_blobs(payload)
    raw = _dump(payload)
    if len(raw) <= cap:
        return raw
    for key in ("logs", "hypotheses", "anomalies"):
        if key in payload:
            payload.pop(key)
            raw = _dump(payload)
            if len(raw) <= cap:
                return raw
    facts_rows = payload.get("facts")
    if isinstance(facts_rows, list) and len(facts_rows) > 6:
        payload["facts"] = facts_rows[:6]
        raw = _dump(payload)
        if len(raw) <= cap:
            return raw
    return raw[:cap]


def drop_prom_blobs(value: Any) -> Any:
    """Strip Prometheus matrices / instant vectors (``values: [[ts, x], …]``)."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if lowered == "value" and _is_prom_values(item):
                out[key] = _prom_scalar(item)
                continue
            if lowered == "values" and _is_prom_values(item):
                continue
            if lowered in {"result", "data"} and _is_prom_api_block(item):
                continue
            if lowered == "metric" and _is_prom_labelset(item):
                continue
            dropped = drop_prom_blobs(item)
            if dropped is not None:
                out[key] = dropped
        return out
    if isinstance(value, list):
        if _is_prom_values(value):
            return None
        cleaned = []
        for item in value:
            if isinstance(item, dict) and _is_prom_series(item):
                continue
            dropped = drop_prom_blobs(item)
            if dropped is not None:
                cleaned.append(dropped)
        return cleaned
    return value


def _rewrite_payload(
    context: dict[str, Any],
    *,
    facts: list[dict[str, Any]] | None,
    hypotheses: list[dict[str, Any]] | None,
    draft: dict[str, Any] | None,
) -> dict[str, Any]:
    incident = context.get("incident") if isinstance(context.get("incident"), dict) else {}
    asset = context.get("asset") if isinstance(context.get("asset"), dict) else {}
    payload: dict[str, Any] = {}
    header = {
        key: incident[key]
        for key in ("number", "title", "severity")
        if incident.get(key) not in (None, "")
    }
    host = asset.get("hostname") or incident.get("asset")
    if host:
        header["host"] = host
    if header:
        payload["incident"] = header

    alert_names = _alert_names(context)
    if alert_names:
        payload["alerts"] = alert_names

    fact_texts = _fact_texts(facts if facts is not None else context.get("facts"))
    if fact_texts:
        payload["facts"] = fact_texts

    metrics = _metric_snapshots(context)
    if metrics:
        payload["metrics"] = metrics

    logs = _log_snippets(context)
    if logs:
        payload["logs"] = logs

    hyp_rows = _hypothesis_rows(hypotheses if hypotheses is not None else context.get("hypotheses"))
    if hyp_rows:
        payload["hypotheses"] = hyp_rows

    anomalies = _anomaly_texts(context.get("anomalies"))
    if anomalies:
        payload["anomalies"] = anomalies

    playrule = _playrule_row(context.get("playrules"))
    if playrule:
        payload["playrule"] = playrule

    limitations = [
        str(item)[:200]
        for item in (context.get("limitations") or [])
        if item
    ][:_MAX_LIMITATIONS]
    if limitations:
        payload["limitations"] = limitations

    if isinstance(draft, dict):
        packed = {
            key: str(draft[key]).strip()[:400]
            for key in ("summary", "likely_cause", "recommended_action")
            if str(draft.get(key) or "").strip()
        }
        if packed:
            payload["draft"] = packed
    return payload


def _dump(payload: dict[str, Any]) -> str:
    return json.dumps(payload, default=str, ensure_ascii=False)


def _is_unix_ts(value: Any) -> bool:
    try:
        return float(value) >= _UNIX_TS_MIN
    except (TypeError, ValueError):
        return False


def _is_prom_sample(item: Any) -> bool:
    if not isinstance(item, (list, tuple)) or len(item) != 2:
        return False
    if not _is_unix_ts(item[0]):
        return False
    try:
        float(item[1])
        return True
    except (TypeError, ValueError):
        return False


def _is_prom_values(value: Any) -> bool:
    if not isinstance(value, list) or not value:
        return False
    if _is_prom_sample(value) and not isinstance(value[0], (list, tuple)):
        return True
    head = value[: min(4, len(value))]
    return bool(head) and all(_is_prom_sample(row) for row in head)


def _prom_scalar(value: Any) -> Any:
    if isinstance(value, (list, tuple)) and len(value) == 2 and _is_prom_sample(value):
        try:
            return float(value[1])
        except (TypeError, ValueError):
            return value[1]
    return value


def _is_prom_labelset(item: Any) -> bool:
    return isinstance(item, dict) and ("__name__" in item or "instance" in item)


def _is_prom_series(item: dict[str, Any]) -> bool:
    return "metric" in item and ("values" in item or "value" in item)


def _is_prom_api_block(item: Any) -> bool:
    if isinstance(item, list) and item and isinstance(item[0], dict) and _is_prom_series(item[0]):
        return True
    if isinstance(item, dict):
        if item.get("resultType") in {"matrix", "vector", "scalar"}:
            return True
        inner = item.get("result")
        if isinstance(inner, list) and inner and isinstance(inner[0], dict) and _is_prom_series(inner[0]):
            return True
    return False


def _alert_names(context: dict[str, Any]) -> list[str]:
    names: list[str] = []
    rows = context.get("alerts")
    if not rows:
        alert = context.get("alert")
        rows = [alert] if alert else []
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = row.get("alertname") or row.get("name")
        if name and str(name) not in names:
            names.append(str(name))
    return names[:6]


def _fact_texts(facts: Any) -> list[str]:
    texts: list[str] = []
    if not isinstance(facts, list):
        return texts
    for item in facts:
        if isinstance(item, dict):
            text = str(item.get("text") or "").strip()
        else:
            text = str(item).strip()
        if text:
            texts.append(text[:240])
        if len(texts) >= _MAX_FACTS:
            break
    return texts


def _metric_unit(name: str, unit: Any) -> str:
    if unit:
        return str(unit)
    if "percent" in name or name.endswith("_usage"):
        return "percent"
    return ""


def _add_metric(found: list[dict[str, Any]], seen: set[str], name: Any, value: Any, unit: Any = "") -> None:
    label = str(name or "").strip()
    if not label or label in seen or label in {"queries", "error", "status", "data", "raw"}:
        return
    value = _prom_scalar(value)
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return
    seen.add(label)
    row: dict[str, Any] = {"name": label, "value": numeric}
    unit_s = _metric_unit(label, unit)
    if unit_s:
        row["unit"] = unit_s
    found.append(row)


def _metric_snapshots(context: dict[str, Any]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    metrics = context.get("metrics")
    if isinstance(metrics, dict):
        for key, raw in metrics.items():
            if isinstance(raw, dict) and "value" in raw:
                _add_metric(found, seen, raw.get("name") or key, raw.get("value"), raw.get("unit"))
            else:
                _add_metric(found, seen, key, raw)
    for item in context.get("evidence") or []:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("type") or item.get("kind") or "").upper()
        content = item.get("content")
        if kind not in {"METRIC", "METRICS"} and not (isinstance(content, dict) and content.get("type") == "metric"):
            continue
        if isinstance(content, dict):
            _add_metric(found, seen, content.get("name"), content.get("value"), content.get("unit"))
        if len(found) >= _MAX_METRICS:
            break
    return found[:_MAX_METRICS]


def _log_snippets(context: dict[str, Any]) -> list[str]:
    snippets: list[str] = []

    def add(text: str) -> None:
        cleaned = text.strip()
        if cleaned:
            snippets.append(cleaned[:_MAX_LOG_CHARS])

    for line in context.get("logs") or []:
        add(line if isinstance(line, str) else str(line))
        if len(snippets) >= _MAX_LOGS:
            return snippets
    for item in context.get("evidence") or []:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("type") or item.get("kind") or "").upper()
        if kind != "LOG":
            continue
        content = item.get("content")
        if isinstance(content, dict):
            msg = str(content.get("message") or content.get("line") or "")
            sev = str(content.get("severity") or "").strip()
            add(f"{sev}: {msg}" if sev else msg)
        elif content:
            add(str(content))
        if len(snippets) >= _MAX_LOGS:
            break
    return snippets[:_MAX_LOGS]


def _hypothesis_rows(hypotheses: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if not isinstance(hypotheses, list):
        return rows
    for item in hypotheses:
        if not isinstance(item, dict):
            continue
        summary = str(item.get("summary") or "").strip()
        if not summary:
            continue
        packed: dict[str, Any] = {"summary": summary[:200]}
        if item.get("id"):
            packed["id"] = item["id"]
        if item.get("confidence") is not None:
            packed["confidence"] = item["confidence"]
        rows.append(packed)
        if len(rows) >= _MAX_HYPOTHESES:
            break
    return rows


def _anomaly_texts(anomalies: Any) -> list[str]:
    texts: list[str] = []
    if not isinstance(anomalies, list):
        return texts
    for item in anomalies:
        if isinstance(item, dict):
            text = str(item.get("summary") or "").strip()
        else:
            text = str(item).strip()
        if text:
            texts.append(text[:200])
        if len(texts) >= _MAX_ANOMALIES:
            break
    return texts


def _playrule_row(playrules: Any) -> dict[str, Any] | None:
    if not isinstance(playrules, list) or not playrules:
        return None
    rule = playrules[0]
    if not isinstance(rule, dict):
        return None
    packed = {
        key: rule[key]
        for key in ("name", "playbook")
        if rule.get(key)
    }
    return packed or None


_NUM = re.compile(r"\d+(?:\.\d+)?")


def _number_set(text: str) -> set[float]:
    out: set[float] = set()
    for token in _NUM.findall(text or ""):
        try:
            out.add(round(float(token), 1))
        except ValueError:
            continue
    return out


def ground_llm_fields(
    payload: dict[str, Any] | None,
    *,
    draft: dict[str, str],
    allowed_text: str,
) -> tuple[dict[str, str], bool]:
    """Keep LLM prose only when every number already appears in facts/draft. Returns (fields, invented)."""
    payload = payload if isinstance(payload, dict) else {}
    allowed = _number_set(allowed_text)
    for value in draft.values():
        allowed |= _number_set(str(value or ""))
    out: dict[str, str] = {}
    invented = False
    for key in ("summary", "likely_cause", "recommended_action"):
        draft_text = str(draft.get(key) or "").strip()
        text = str(payload.get(key) or "").strip() or draft_text
        extra = _number_set(text) - allowed
        if extra:
            invented = True
            out[key] = draft_text
        else:
            out[key] = text
    return out, invented


def validate_recommendation(text: str) -> str:
    cleaned = (text or "").strip()
    if not cleaned:
        return "Engineer should inspect evidence and the matched playbook. AI has not modified the system."
    lowered = cleaned.lower()
    if any(token in lowered for token in SHELLISH):
        return f"RECOMMENDED ACTION (not executed): {cleaned}"
    if cleaned.lower().startswith("action executed"):
        return "RECOMMENDED ACTION (not executed): " + cleaned.split(":", 1)[-1].strip()
    return cleaned
