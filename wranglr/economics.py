"""Agent economics, per-call metric parsing, reporting, and cost-aware provider selection.

Provider configuration supports two optional rate fields named ``input_price`` and
``output_price``, both optional floats expressed in USD per one million tokens.
When a provider call does not report an explicit ``cost_usd`` value, those rates
produce clearly labelled cost estimates without overwriting reported costs.
"""

from __future__ import annotations

import importlib
import math
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any

METRIC_KEYS: tuple[str, ...] = (
    "input_tokens",
    "output_tokens",
    "cached_tokens",
    "cost_usd",
)

_INPUT_KEYS: tuple[str, ...] = (
    "input_tokens",
    "inputTokens",
    "prompt_tokens",
    "promptTokens",
    "promptTokenCount",
    "input_token_count",
)
_OUTPUT_KEYS: tuple[str, ...] = (
    "output_tokens",
    "outputTokens",
    "completion_tokens",
    "completionTokens",
    "candidatesTokenCount",
    "output_token_count",
)
_CACHED_KEYS: tuple[str, ...] = (
    "cached_tokens",
    "cachedTokens",
    "cached_input_tokens",
    "cachedInputTokens",
    "cache_read_input_tokens",
    "cacheReadInputTokens",
    "cachedReadTokens",
    "cached_read_tokens",
    "cachedContentTokenCount",
    "cached",
)
_COST_KEYS: tuple[str, ...] = (
    "total_cost_usd",
    "totalCostUsd",
    "totalCostUSD",
    "cost_usd",
    "costUsd",
    "costUSD",
)
_USAGE_CONTAINER_KEYS: tuple[str, ...] = (
    "usage",
    "usageMetadata",
    "usage_metadata",
    "tokenUsage",
    "token_usage",
    "metrics",
    "stats",
)
_IGNORED_EVENT_TYPES: frozenset[str] = frozenset({
    "rate_limit_event",
    "thread.started",
    "turn.started",
    "item.started",
    "item.completed",
    "system",
})

_DEFAULT_REF_INPUT_TOKENS = 4_000.0
_DEFAULT_REF_OUTPUT_TOKENS = 1_000.0


def _as_nonneg_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and math.isfinite(value) and value >= 0.0 and value.is_integer():
        return int(value)
    return None


def _as_nonneg_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        converted = float(value)
        return converted if math.isfinite(converted) and converted >= 0.0 else None
    return None


def _first_int(data: Mapping[str, Any], keys: tuple[str, ...]) -> int | None:
    for key in keys:
        if key in data:
            parsed = _as_nonneg_int(data.get(key))
            if parsed is not None:
                return parsed
    return None


def _extract_cost_usd(data: Mapping[str, Any]) -> float | None:
    for key in _COST_KEYS:
        if key in data:
            parsed = _as_nonneg_float(data.get(key))
            if parsed is not None:
                return parsed
    cost = data.get("cost")
    if isinstance(cost, Mapping):
        currency = cost.get("currency")
        if isinstance(currency, str) and currency.strip().upper() == "USD":
            return _as_nonneg_float(cost.get("amount"))
    return None


def _extract_flat_metrics(data: Mapping[str, Any]) -> dict[str, int | float]:
    out: dict[str, int | float] = {}
    inp = _first_int(data, _INPUT_KEYS)
    if inp is not None:
        out["input_tokens"] = inp
    out_tok = _first_int(data, _OUTPUT_KEYS)
    if out_tok is not None:
        out["output_tokens"] = out_tok
    cached = _first_int(data, _CACHED_KEYS)
    if cached is None:
        for details_key in ("input_tokens_details", "prompt_tokens_details"):
            details = data.get(details_key)
            if isinstance(details, Mapping):
                cached = _first_int(details, ("cached_tokens", "cachedTokens"))
                if cached is not None:
                    break
    if cached is not None:
        out["cached_tokens"] = cached
    cost = _extract_cost_usd(data)
    if cost is not None:
        out["cost_usd"] = cost
    return out


def _extract_model_usage(model_usage: Mapping[str, Any]) -> dict[str, int | float]:
    totals: dict[str, int | float] = {}
    for entry in model_usage.values():
        if not isinstance(entry, Mapping):
            continue
        parsed = _extract_flat_metrics(entry)
        for key, value in parsed.items():
            if key == "cost_usd":
                totals[key] = float(totals.get(key, 0.0)) + float(value)
            else:
                totals[key] = int(totals.get(key, 0)) + int(value)
    return totals


def _merge_missing(target: dict[str, int | float], source: Mapping[str, int | float]) -> None:
    for key in METRIC_KEYS:
        if key not in target and key in source:
            target[key] = source[key]


def _extract_from_container(container: Mapping[str, Any]) -> dict[str, int | float]:
    result: dict[str, int | float] = {}
    for subkey in _USAGE_CONTAINER_KEYS:
        sub = container.get(subkey)
        if isinstance(sub, Mapping):
            parsed = _extract_flat_metrics(sub)
            if parsed:
                _merge_missing(result, parsed)
                break
    _merge_missing(result, _extract_flat_metrics(container))
    meta = container.get("_meta")
    if isinstance(meta, Mapping):
        _merge_missing(result, _extract_from_container(meta))
    for model_key in ("modelUsage", "model_usage"):
        model_usage = container.get(model_key)
        if isinstance(model_usage, Mapping):
            _merge_missing(result, _extract_model_usage(model_usage))
    return result


def sanitize_metrics(metrics: Mapping[str, Any] | None) -> dict[str, int | float]:
    """Return a clean copy containing only known non-negative numeric metric keys."""
    if not isinstance(metrics, Mapping):
        return {}
    clean: dict[str, int | float] = {}
    for key in ("input_tokens", "output_tokens", "cached_tokens"):
        if key in metrics:
            value = _as_nonneg_int(metrics.get(key))
            if value is not None:
                clean[key] = value
    if "cost_usd" in metrics:
        cost = _as_nonneg_float(metrics.get("cost_usd"))
        if cost is not None:
            clean["cost_usd"] = cost
    return clean


def parse_event(event: dict) -> dict[str, int | float]:
    """Extract known numeric usage and cost metrics from a single provider event.

    Supports Codex JSONL ``turn.completed`` usage, Claude ``result`` usage and
    ``total_cost_usd`` (with ``modelUsage`` fallback), Claude ``assistant`` message
    usage, Agy ``result`` payloads, OpenAI ``response.completed``, Gemini
    ``usageMetadata``, and ACP ``session/update`` notifications or JSON-RPC results.
    Unknown or unverified metrics are omitted rather than guessed.
    """
    if not isinstance(event, Mapping):
        return {}
    kind = event.get("type")
    if isinstance(kind, str) and kind in _IGNORED_EVENT_TYPES:
        return {}
    if event.get("event") == "step_update":
        return {}

    if event.get("method") == "thread/tokenUsage/updated":
        params = event.get("params")
        usage = params.get("tokenUsage") if isinstance(params, Mapping) else None
        if isinstance(usage, Mapping):
            for key in ("last", "total"):
                counts = usage.get(key)
                if isinstance(counts, Mapping):
                    parsed = _extract_flat_metrics(counts)
                    if parsed:
                        return parsed
        return {}

    if event.get("method") == "session/update":
        params = event.get("params")
        if not isinstance(params, Mapping):
            return {}
        out: dict[str, int | float] = {}
        update = params.get("update")
        if isinstance(update, Mapping):
            _merge_missing(out, _extract_from_container(update))
        _merge_missing(out, _extract_from_container(params))
        return out

    if "sessionUpdate" in event:
        return _extract_from_container(event)

    if kind == "assistant":
        out = {}
        message = event.get("message")
        if isinstance(message, Mapping):
            usage = message.get("usage")
            if isinstance(usage, Mapping):
                _merge_missing(out, _extract_flat_metrics(usage))
            cost = _extract_cost_usd(message)
            if cost is not None and "cost_usd" not in out:
                out["cost_usd"] = cost
        top_cost = _extract_cost_usd(event)
        if top_cost is not None and "cost_usd" not in out:
            out["cost_usd"] = top_cost
        return out

    if kind == "response.completed":
        response = event.get("response")
        if isinstance(response, Mapping):
            return _extract_from_container(response)
        return _extract_from_container(event)

    result_payload = event.get("result")
    if isinstance(result_payload, Mapping):
        out = _extract_from_container(result_payload)
        _merge_missing(out, _extract_from_container(event))
        return out

    return _extract_from_container(event)


def _is_authoritative_event(event: Mapping[str, Any]) -> bool:
    if event.get("type") == "result" or event.get("event") == "result":
        return True
    return isinstance(event.get("result"), Mapping)


def _is_snapshot_event(event: Mapping[str, Any]) -> bool:
    if event.get("method") == "thread/tokenUsage/updated":
        return True
    if event.get("method") == "session/update":
        params = event.get("params")
        update = params.get("update") if isinstance(params, Mapping) else None
        if isinstance(update, Mapping):
            if update.get("delta") or update.get("incremental"):
                return False
            return update.get("sessionUpdate") == "usage_update"
        return False
    if event.get("sessionUpdate") == "usage_update":
        return not (event.get("delta") or event.get("incremental"))
    return False


class CallMetrics:
    """Aggregate streaming events for a single provider call without double-counting."""

    def __init__(self) -> None:
        self._authoritative: dict[str, int | float] = {}
        self._incremental: dict[str, int | float] = {}
        self._snapshot: dict[str, int | float] = {}
        self._assistant_by_id: dict[str, dict[str, int | float]] = {}
        self._assistant_anonymous: list[dict[str, int | float]] = []
        self._emitted = False

    def add_event(self, event: dict) -> dict[str, int | float]:
        """Parse and incorporate one provider event, returning its parsed metrics."""
        parsed = parse_event(event)
        if not parsed:
            return {}
        if _is_authoritative_event(event):
            self._authoritative.update(parsed)
        elif event.get("type") == "assistant":
            message = event.get("message")
            msg_id = message.get("id") if isinstance(message, Mapping) else None
            if isinstance(msg_id, str) and msg_id.strip():
                self._assistant_by_id[msg_id.strip()] = dict(parsed)
            else:
                self._assistant_anonymous.append(dict(parsed))
        elif _is_snapshot_event(event):
            self._snapshot.update(parsed)
        else:
            for key, value in parsed.items():
                if key == "cost_usd":
                    self._incremental[key] = float(self._incremental.get(key, 0.0)) + float(value)
                else:
                    self._incremental[key] = int(self._incremental.get(key, 0)) + int(value)
        return parsed

    def _assistant_totals(self) -> dict[str, int | float]:
        totals: dict[str, int | float] = {}
        for entry in (*self._assistant_by_id.values(), *self._assistant_anonymous):
            for key, value in entry.items():
                if key == "cost_usd":
                    totals[key] = float(totals.get(key, 0.0)) + float(value)
                else:
                    totals[key] = int(totals.get(key, 0)) + int(value)
        return totals

    def summary(self) -> dict[str, int | float]:
        """Return the aggregated per-call metrics dict containing only known numeric keys."""
        assistant = self._assistant_totals()
        out: dict[str, int | float] = {}
        for key in METRIC_KEYS:
            if key in self._authoritative:
                out[key] = self._authoritative[key]
            elif key in self._incremental:
                out[key] = self._incremental[key]
            elif key in self._snapshot:
                out[key] = self._snapshot[key]
            elif key in assistant:
                out[key] = assistant[key]
        return out

    def emit(self, callback: Callable[[dict[str, int | float]], Any] | None) -> dict[str, int | float]:
        """Invoke ``callback`` at most once with the final per-call metrics summary."""
        data = self.summary()
        if not self._emitted and callback is not None:
            self._emitted = True
            callback(data)
        return data


def _provider_prices(provider: Any) -> tuple[float | None, float | None]:
    if provider is None:
        return None, None
    if isinstance(provider, Mapping):
        raw_in = provider.get("input_price")
        raw_out = provider.get("output_price")
    else:
        raw_in = getattr(provider, "input_price", None)
        raw_out = getattr(provider, "output_price", None)
    return _as_nonneg_float(raw_in), _as_nonneg_float(raw_out)


def estimate_cost(metrics: Mapping[str, Any] | None, provider: Any) -> float | None:
    """Estimate call cost in USD from token counts and provider per-million USD rates.

    Uses ``provider.input_price`` and ``provider.output_price`` (USD per one million
    tokens). Returns ``None`` when rates or token counts are insufficient to compute
    an estimate without guessing.
    """
    clean = sanitize_metrics(metrics)
    in_tokens = clean.get("input_tokens")
    out_tokens = clean.get("output_tokens")
    if in_tokens is None and out_tokens is None:
        return None
    in_price, out_price = _provider_prices(provider)
    if in_price is None and out_price is None:
        return None
    total = 0.0
    if in_tokens is not None and in_tokens > 0:
        if in_price is None:
            return None
        total += (int(in_tokens) * in_price) / 1_000_000.0
    if out_tokens is not None and out_tokens > 0:
        if out_price is None:
            return None
        total += (int(out_tokens) * out_price) / 1_000_000.0
    return total


def _resolve_providers(project: Any, providers: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if providers is not None:
        return providers
    attached = getattr(project, "providers", None)
    if isinstance(attached, Mapping):
        return attached
    try:
        mod = importlib.import_module("wranglr.providers")
    except Exception:
        return {}
    for attr in ("PROVIDERS", "providers"):
        mapping = getattr(mod, attr, None)
        if isinstance(mapping, Mapping):
            return mapping
    return {}


def _iter_project_calls(project: Any) -> Iterable[Mapping[str, Any]]:
    if project is None:
        return
    turns = getattr(project, "turns", None) or ()
    seen_nodes: set[int] = set()
    for turn in turns:
        nodes = [turn, *(getattr(turn, "assignments", None) or ())]
        for node in nodes:
            node_id = id(node)
            if node_id in seen_nodes:
                continue
            seen_nodes.add(node_id)
            calls = getattr(node, "calls", None) or ()
            for entry in calls:
                if isinstance(entry, Mapping):
                    yield entry


def record(
    node: Any,
    provider_key: str,
    metrics: dict | None,
    elapsed: float,
    failed: bool,
    *,
    provider: Any = None,
    providers: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Append a JSON-serializable call record to ``node.calls`` and return it."""
    clean = sanitize_metrics(metrics)
    duration = _as_nonneg_float(elapsed)
    entry: dict[str, Any] = {
        "provider": str(provider_key),
        "elapsed": duration if duration is not None else 0.0,
        "failed": bool(failed),
        "timestamp": time.time(),
    }
    entry.update(clean)
    if "cost_usd" not in clean:
        stored_est = (
            _as_nonneg_float(metrics.get("estimated_cost_usd"))
            if isinstance(metrics, Mapping)
            else None
        )
        if stored_est is not None:
            entry["estimated_cost_usd"] = stored_est
        else:
            prov = provider
            if prov is None and isinstance(providers, Mapping):
                prov = providers.get(provider_key)
            est = estimate_cost(clean, prov)
            if est is not None:
                entry["estimated_cost_usd"] = est
    calls = getattr(node, "calls", None)
    if calls is None:
        calls = []
        node.calls = calls
    calls.append(entry)
    return entry


def _format_duration(seconds: float) -> str:
    if seconds < 60.0:
        return f"{seconds:.1f}s"
    if seconds < 3600.0:
        mins, rem = divmod(seconds, 60.0)
        return f"{int(mins)}m {rem:.1f}s"
    hours, rem = divmod(seconds, 3600.0)
    mins, secs = divmod(rem, 60.0)
    return f"{int(hours)}h {int(mins)}m {secs:.0f}s"


def _format_usd(amount: float) -> str:
    if amount == 0.0:
        return "$0.0000"
    if amount < 0.0001:
        return f"${amount:.6f}"
    if amount < 1.0:
        return f"${amount:.4f}"
    return f"${amount:.2f}"


class _ProviderBucket:
    def __init__(self) -> None:
        self.calls = 0
        self.failures = 0
        self.elapsed = 0.0
        self.input_tokens = 0
        self.output_tokens = 0
        self.cached_tokens = 0
        self.has_input = False
        self.has_output = False
        self.has_cached = False
        self.reported_cost = 0.0
        self.reported_cost_calls = 0
        self.estimated_cost = 0.0
        self.estimated_cost_calls = 0
        self.recent_outcomes: list[bool] = []

    def add(self, call: Mapping[str, Any], provider_cfg: Any) -> None:
        self.calls += 1
        failed = bool(call.get("failed", False))
        if failed:
            self.failures += 1
        self.recent_outcomes.append(failed)
        elapsed = _as_nonneg_float(call.get("elapsed"))
        if elapsed is not None:
            self.elapsed += elapsed

        inp = _as_nonneg_int(call.get("input_tokens"))
        if inp is not None:
            self.input_tokens += inp
            self.has_input = True
        out_tok = _as_nonneg_int(call.get("output_tokens"))
        if out_tok is not None:
            self.output_tokens += out_tok
            self.has_output = True
        cached = _as_nonneg_int(call.get("cached_tokens"))
        if cached is not None:
            self.cached_tokens += cached
            self.has_cached = True

        reported = _as_nonneg_float(call.get("cost_usd"))
        if reported is not None:
            self.reported_cost += reported
            self.reported_cost_calls += 1
        else:
            est = _as_nonneg_float(call.get("estimated_cost_usd"))
            if est is None:
                est = estimate_cost(call, provider_cfg)
            if est is not None:
                self.estimated_cost += est
                self.estimated_cost_calls += 1

    @property
    def failure_streak(self) -> int:
        streak = 0
        for failed in reversed(self.recent_outcomes):
            if failed:
                streak += 1
            else:
                break
        return streak

    @property
    def priced_calls(self) -> int:
        return self.reported_cost_calls + self.estimated_cost_calls

    @property
    def avg_cost_usd(self) -> float | None:
        if self.reported_cost_calls > 0:
            return self.reported_cost / self.reported_cost_calls
        if self.estimated_cost_calls > 0:
            return self.estimated_cost / self.estimated_cost_calls
        return None


def _collect_buckets(
    project: Any,
    providers: Mapping[str, Any] | None = None,
) -> dict[str, _ProviderBucket]:
    resolved = _resolve_providers(project, providers)
    buckets: dict[str, _ProviderBucket] = {}
    for call in _iter_project_calls(project):
        key = str(call.get("provider") or "unknown")
        bucket = buckets.get(key)
        if bucket is None:
            bucket = _ProviderBucket()
            buckets[key] = bucket
        bucket.add(call, resolved.get(key))
    return buckets


def _format_tokens(bucket: _ProviderBucket) -> str:
    parts: list[str] = []
    if bucket.has_input:
        parts.append(f"{bucket.input_tokens:,} in")
    if bucket.has_output:
        parts.append(f"{bucket.output_tokens:,} out")
    if bucket.has_cached:
        parts.append(f"{bucket.cached_tokens:,} cached")
    return ", ".join(parts) if parts else "n/a"


def _format_costs(bucket: _ProviderBucket) -> str:
    parts: list[str] = []
    if bucket.reported_cost_calls > 0:
        label = f"{_format_usd(bucket.reported_cost)} reported"
        if bucket.estimated_cost_calls == 0 and bucket.reported_cost_calls < bucket.calls:
            label += f" ({bucket.reported_cost_calls}/{bucket.calls} calls)"
        parts.append(label)
    if bucket.estimated_cost_calls > 0:
        label = f"~{_format_usd(bucket.estimated_cost)} est."
        if bucket.reported_cost_calls == 0 and bucket.estimated_cost_calls < bucket.calls:
            label += f" ({bucket.estimated_cost_calls}/{bucket.calls} calls)"
        parts.append(label)
    if not parts:
        return "n/a"
    text = " + ".join(parts)
    priced = bucket.reported_cost_calls + bucket.estimated_cost_calls
    if bucket.reported_cost_calls > 0 and bucket.estimated_cost_calls > 0 and priced < bucket.calls:
        text += f" ({priced}/{bucket.calls} calls)"
    return text


def stats(project: Any, providers: Mapping[str, Any] | None = None) -> str:
    """Build a readable multiline economics summary aggregated across a project by provider."""
    buckets = _collect_buckets(project, providers)
    if not buckets:
        return "No provider calls recorded yet."

    total = _ProviderBucket()
    for bucket in buckets.values():
        total.calls += bucket.calls
        total.failures += bucket.failures
        total.elapsed += bucket.elapsed
        total.input_tokens += bucket.input_tokens
        total.output_tokens += bucket.output_tokens
        total.cached_tokens += bucket.cached_tokens
        total.has_input |= bucket.has_input
        total.has_output |= bucket.has_output
        total.has_cached |= bucket.has_cached
        total.reported_cost += bucket.reported_cost
        total.reported_cost_calls += bucket.reported_cost_calls
        total.estimated_cost += bucket.estimated_cost
        total.estimated_cost_calls += bucket.estimated_cost_calls

    call_word = "call" if total.calls == 1 else "calls"
    lines = [
        f"Project economics ({total.calls} {call_word}, {total.failures} failed, "
        f"{_format_duration(total.elapsed)})"
    ]
    for key in sorted(buckets):
        bucket = buckets[key]
        unit = "call" if bucket.calls == 1 else "calls"
        lines.append(
            f"  {key}: {bucket.calls} {unit} ({bucket.failures} failed), "
            f"{_format_duration(bucket.elapsed)} | tokens: {_format_tokens(bucket)} | "
            f"cost: {_format_costs(bucket)}"
        )
    if len(buckets) > 1:
        lines.append(
            f"Total: {total.calls} {call_word} ({total.failures} failed), "
            f"{_format_duration(total.elapsed)} | tokens: {_format_tokens(total)} | "
            f"cost: {_format_costs(total)}"
        )
    return "\n".join(lines)


def _usage_state(entry: Any) -> tuple[float | None, bool]:
    if entry is None:
        return None, False
    if isinstance(entry, Mapping):
        raw_cap = entry.get("capacity")
        limited = bool(entry.get("limited", False) or entry.get("blocked", False))
    else:
        raw_cap = getattr(entry, "capacity", None)
        limited = bool(getattr(entry, "limited", False) or getattr(entry, "blocked", False))
    cap = _as_nonneg_float(raw_cap)
    return cap, limited


def _reference_tokens(buckets: Mapping[str, _ProviderBucket]) -> tuple[float, float]:
    total_in = sum(b.input_tokens for b in buckets.values() if b.has_input)
    in_calls = sum(b.calls for b in buckets.values() if b.has_input)
    total_out = sum(b.output_tokens for b in buckets.values() if b.has_output)
    out_calls = sum(b.calls for b in buckets.values() if b.has_output)
    ref_in = (total_in / in_calls) if in_calls > 0 and total_in > 0 else _DEFAULT_REF_INPUT_TOKENS
    ref_out = (total_out / out_calls) if out_calls > 0 and total_out > 0 else _DEFAULT_REF_OUTPUT_TOKENS
    return ref_in, ref_out


def _rate_per_call_usd(provider: Any, ref_in: float, ref_out: float) -> float | None:
    in_price, out_price = _provider_prices(provider)
    if in_price is None and out_price is None:
        return None
    if in_price is not None and out_price is not None:
        return (ref_in * in_price + ref_out * out_price) / 1_000_000.0
    if in_price is not None:
        return ((ref_in + ref_out) * in_price) / 1_000_000.0
    return ((ref_in + ref_out) * out_price) / 1_000_000.0


def _normalized_cost_scores(costs: Mapping[str, float | None]) -> dict[str, float]:
    known = [val for val in costs.values() if val is not None]
    if not known:
        return {key: 0.5 for key in costs}
    min_c = min(known)
    max_c = max(known)
    if math.isclose(min_c, max_c, rel_tol=1e-9, abs_tol=1e-12):
        known_score = 1.0 if min_c == 0.0 else 0.5
        return {key: (known_score if val is not None else 0.5) for key, val in costs.items()}
    positives = [val for val in known if val > 0.0]
    eps = max((min(positives) * 0.1) if positives else 1e-6, 1e-6)
    lo = math.log(min_c + eps)
    hi = math.log(max_c + eps)
    span = hi - lo
    scores: dict[str, float] = {}
    for key, val in costs.items():
        if val is None:
            scores[key] = 0.5
        else:
            scores[key] = max(0.0, min(1.0, 1.0 - (math.log(val + eps) - lo) / span))
    return scores


def _normalized_speed_scores(latencies: Mapping[str, float | None]) -> dict[str, float]:
    known = [val for val in latencies.values() if val is not None and val > 0.0]
    if len(known) < 2:
        return {key: 0.5 for key in latencies}
    min_l = min(known)
    max_l = max(known)
    if math.isclose(min_l, max_l, rel_tol=1e-9, abs_tol=1e-9):
        return {key: 0.5 for key in latencies}
    span = max_l - min_l
    return {
        key: (0.5 if val is None or val <= 0.0 else max(0.0, min(1.0, 1.0 - (val - min_l) / span)))
        for key, val in latencies.items()
    }


def choose(
    candidates: list[str],
    providers: dict,
    usage: dict,
    project: Any,
    priority: str = "normal",
) -> str:
    """Choose the most economical healthy provider from ``candidates``.

    Balances configured per-million token rates and historical call costs against
    historical reliability, recent failure streaks, and remaining quota capacity
    (safely handling ``usage[key].capacity is None``). Always returns one of the
    supplied ``candidates``.
    """
    unique: list[str] = []
    seen: set[str] = set()
    for key in candidates:
        if key not in seen:
            seen.add(key)
            unique.append(key)
    if not unique:
        raise ValueError("No candidate providers provided.")
    if len(unique) == 1:
        return unique[0]

    provider_map = providers if isinstance(providers, Mapping) else {}
    usage_map = usage if isinstance(usage, Mapping) else {}
    buckets = _collect_buckets(project, provider_map)
    ref_in, ref_out = _reference_tokens(buckets)

    raw_usage = {key: _usage_state(usage_map.get(key)) for key in unique}
    scale_pct = any(cap is not None and cap > 1.0 for cap, _ in raw_usage.values())

    estimated_costs: dict[str, float | None] = {}
    avg_latencies: dict[str, float | None] = {}
    for key in unique:
        bucket = buckets.get(key)
        rate_cost = _rate_per_call_usd(provider_map.get(key), ref_in, ref_out)
        hist_cost = bucket.avg_cost_usd if bucket is not None else None
        if hist_cost is not None and rate_cost is not None:
            weight_hist = bucket.priced_calls / (bucket.priced_calls + 1.0)
            estimated_costs[key] = weight_hist * hist_cost + (1.0 - weight_hist) * rate_cost
        elif hist_cost is not None:
            estimated_costs[key] = hist_cost
        else:
            estimated_costs[key] = rate_cost
        avg_latencies[key] = (
            (bucket.elapsed / bucket.calls)
            if bucket is not None and bucket.calls > 0 and bucket.elapsed > 0.0
            else None
        )

    cost_scores = _normalized_cost_scores(estimated_costs)
    speed_scores = _normalized_speed_scores(avg_latencies)

    prio = (priority or "normal").strip().lower()
    if prio in ("low", "background", "bulk", "economy"):
        w_cost, w_rel, w_quota = 0.60, 0.25, 0.15
    elif prio in ("high", "urgent", "critical"):
        w_cost, w_rel, w_quota = 0.08, 0.62, 0.30
    else:
        w_cost, w_rel, w_quota = 0.40, 0.38, 0.22

    best_key = unique[0]
    best_rank: tuple[int, float, int] | None = None

    for index, key in enumerate(unique):
        raw_cap, limited = raw_usage[key]
        if raw_cap is not None:
            cap = min(1.0, (raw_cap / 100.0) if scale_pct else raw_cap)
        else:
            cap = None

        exhausted = limited or (cap is not None and cap <= 0.0)
        if exhausted:
            quota_score = 0.0
            low_quota_penalty = 0.0
        elif cap is None:
            quota_score = 0.75
            low_quota_penalty = 0.0
        else:
            quota_score = cap
            low_quota_penalty = 0.15 if cap < 0.15 else 0.0

        bucket = buckets.get(key)
        if bucket is None or bucket.calls == 0:
            rel_linear = 2.0 / 2.2
            unhealthy = False
        else:
            successes = bucket.calls - bucket.failures
            base_rel = (successes + 2.0) / (bucket.calls + 2.2)
            streak = bucket.failure_streak
            rel_linear = base_rel * (0.85 ** min(streak, 4))
            unhealthy = (bucket.calls >= 2 and (bucket.failures / bucket.calls) >= 0.5) or streak >= 2
        rel_score = rel_linear * rel_linear

        if exhausted:
            tier = 0
        elif unhealthy:
            tier = 1
        else:
            tier = 2

        score = (
            w_cost * cost_scores[key]
            + w_rel * rel_score
            + w_quota * quota_score
            + 0.02 * speed_scores[key]
            - low_quota_penalty
        )
        rank = (tier, score, -index)
        if best_rank is None or rank > best_rank:
            best_rank = rank
            best_key = key

    return best_key
