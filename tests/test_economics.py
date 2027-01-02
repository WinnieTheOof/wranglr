"""Offline unit tests for wranglr.economics."""

import asyncio
import inspect
import json
import math
import unittest
from dataclasses import dataclass
from pathlib import Path

from wranglr import activity, economics
from wranglr.state import Job, Project, Turn


@dataclass
class FakeProvider:
    name: str
    input_price: float | None = None
    output_price: float | None = None


@dataclass
class FakeUsage:
    capacity: float | None = None
    limited: bool = False


class ParseEventTests(unittest.TestCase):
    def test_codex_turn_completed(self) -> None:
        event = {
            "type": "turn.completed",
            "usage": {
                "input_tokens": 1200,
                "cached_input_tokens": 350,
                "output_tokens": 420,
            },
        }
        self.assertEqual(
            economics.parse_event(event),
            {"input_tokens": 1200, "output_tokens": 420, "cached_tokens": 350},
        )

    def test_claude_result_usage_and_total_cost_without_double_counting_model_usage(self) -> None:
        event = {
            "type": "result",
            "subtype": "success",
            "result": "All done.",
            "total_cost_usd": 0.0315,
            "usage": {
                "input_tokens": 500,
                "cache_read_input_tokens": 1800,
                "cache_creation_input_tokens": 200,
                "output_tokens": 140,
            },
            "modelUsage": {
                "claude-sonnet": {
                    "inputTokens": 500,
                    "outputTokens": 140,
                    "cacheReadInputTokens": 1800,
                    "costUSD": 0.0315,
                }
            },
        }
        self.assertEqual(
            economics.parse_event(event),
            {
                "input_tokens": 500,
                "output_tokens": 140,
                "cached_tokens": 1800,
                "cost_usd": 0.0315,
            },
        )

    def test_claude_result_model_usage_fallback(self) -> None:
        event = {
            "type": "result",
            "result": "Done",
            "modelUsage": {
                "m1": {"inputTokens": 100, "outputTokens": 40, "costUSD": 0.01},
                "m2": {"inputTokens": 250, "outputTokens": 60, "costUSD": 0.02},
            },
        }
        parsed = economics.parse_event(event)
        self.assertEqual(parsed["input_tokens"], 350)
        self.assertEqual(parsed["output_tokens"], 100)
        self.assertAlmostEqual(parsed["cost_usd"], 0.03)
        self.assertNotIn("cached_tokens", parsed)

    def test_acp_session_update_usage_and_usd_cost(self) -> None:
        event = {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "sess-1",
                "update": {
                    "sessionUpdate": "usage_update",
                    "used": 12000,
                    "size": 200000,
                    "usage": {
                        "inputTokens": 800,
                        "outputTokens": 210,
                        "cachedReadTokens": 300,
                    },
                    "cost": {"amount": 0.018, "currency": "USD"},
                },
            },
        }
        self.assertEqual(
            economics.parse_event(event),
            {
                "input_tokens": 800,
                "output_tokens": 210,
                "cached_tokens": 300,
                "cost_usd": 0.018,
            },
        )

    def test_acp_session_update_no_guessing_on_context_window_or_non_usd(self) -> None:
        event = {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "usage_update",
                    "used": 4096,
                    "size": 128000,
                    "cost": {"amount": 0.05, "currency": "EUR"},
                }
            },
        }
        self.assertEqual(economics.parse_event(event), {})

    def test_acp_jsonrpc_result_and_agy_result(self) -> None:
        acp_res = {
            "jsonrpc": "2.0",
            "id": 7,
            "result": {
                "stopReason": "end_turn",
                "usage": {"inputTokens": 450, "outputTokens": 90},
                "cost": {"amount": 0.004, "currency": "USD"},
            },
        }
        self.assertEqual(
            economics.parse_event(acp_res),
            {"input_tokens": 450, "output_tokens": 90, "cost_usd": 0.004},
        )

        agy_res = {
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "response": "ok",
                "usage": {"input_tokens": 300, "output_tokens": 75},
            },
        }
        self.assertEqual(
            economics.parse_event(agy_res),
            {"input_tokens": 300, "output_tokens": 75},
        )

    def test_openai_and_gemini_compatible_events(self) -> None:
        openai_event = {
            "type": "response.completed",
            "response": {
                "usage": {
                    "input_tokens": 600,
                    "output_tokens": 150,
                    "input_tokens_details": {"cached_tokens": 200},
                }
            },
        }
        self.assertEqual(
            economics.parse_event(openai_event),
            {"input_tokens": 600, "output_tokens": 150, "cached_tokens": 200},
        )

        gemini_event = {
            "type": "result",
            "usageMetadata": {
                "promptTokenCount": 900,
                "candidatesTokenCount": 250,
                "cachedContentTokenCount": 400,
            },
        }
        self.assertEqual(
            economics.parse_event(gemini_event),
            {"input_tokens": 900, "output_tokens": 250, "cached_tokens": 400},
        )

    def test_ignores_invalid_values_and_non_metric_events(self) -> None:
        self.assertEqual(
            economics.parse_event({
                "type": "rate_limit_event",
                "rate_limit_info": {"status": "allowed"},
                "input_tokens": 999,
            }),
            {},
        )
        self.assertEqual(
            economics.parse_event({
                "type": "item.completed",
                "item": {"type": "command_execution", "input_tokens": 500},
            }),
            {},
        )
        self.assertEqual(
            economics.parse_event({
                "type": "turn.completed",
                "usage": {
                    "input_tokens": True,
                    "output_tokens": -5,
                    "cached_tokens": math.nan,
                    "cost_usd": math.inf,
                    "extra_metric": 42,
                },
            }),
            {},
        )


class CallMetricsTests(unittest.TestCase):
    def test_sums_multiple_codex_turns(self) -> None:
        acc = economics.CallMetrics()
        acc.add_event({
            "type": "turn.completed",
            "usage": {"input_tokens": 1000, "cached_input_tokens": 400, "output_tokens": 150},
        })
        acc.add_event({
            "type": "turn.completed",
            "usage": {"input_tokens": 1200, "cached_input_tokens": 800, "output_tokens": 250},
        })
        self.assertEqual(
            acc.summary(),
            {"input_tokens": 2200, "output_tokens": 400, "cached_tokens": 1200},
        )

    def test_claude_assistant_plus_result_does_not_double_count(self) -> None:
        acc = economics.CallMetrics()
        acc.add_event({
            "type": "assistant",
            "message": {
                "id": "msg_1",
                "usage": {"input_tokens": 100, "output_tokens": 10},
            },
        })
        acc.add_event({
            "type": "assistant",
            "message": {
                "id": "msg_1",
                "usage": {"input_tokens": 100, "output_tokens": 60},
            },
        })
        acc.add_event({
            "type": "result",
            "result": "final",
            "total_cost_usd": 0.012,
            "usage": {"input_tokens": 100, "output_tokens": 60, "cache_read_input_tokens": 50},
        })
        self.assertEqual(
            acc.summary(),
            {"input_tokens": 100, "output_tokens": 60, "cached_tokens": 50, "cost_usd": 0.012},
        )

    def test_claude_aborted_call_deduplicates_assistant_chunks(self) -> None:
        acc = economics.CallMetrics()
        acc.add_event({
            "type": "assistant",
            "message": {"id": "msg_1", "usage": {"input_tokens": 100, "output_tokens": 5}},
        })
        acc.add_event({
            "type": "assistant",
            "message": {"id": "msg_1", "usage": {"input_tokens": 100, "output_tokens": 45}},
        })
        acc.add_event({
            "type": "assistant",
            "message": {"id": "msg_2", "usage": {"input_tokens": 150, "output_tokens": 30}},
        })
        self.assertEqual(acc.summary(), {"input_tokens": 250, "output_tokens": 75})

    def test_acp_usage_update_snapshots_do_not_double_count(self) -> None:
        acc = economics.CallMetrics()
        acc.add_event({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "usage_update",
                    "usage": {"inputTokens": 200, "outputTokens": 50},
                    "cost": {"amount": 0.005, "currency": "USD"},
                }
            },
        })
        acc.add_event({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "usage_update",
                    "usage": {"inputTokens": 500, "outputTokens": 120},
                    "cost": {"amount": 0.014, "currency": "USD"},
                }
            },
        })
        emitted: list[dict] = []
        acc.emit(emitted.append)
        acc.emit(emitted.append)
        self.assertEqual(len(emitted), 1)
        self.assertEqual(
            emitted[0],
            {"input_tokens": 500, "output_tokens": 120, "cost_usd": 0.014},
        )

    def test_stream_metrics_callback_if_wired(self) -> None:
        if "metrics" not in inspect.signature(activity.Stream.__init__).parameters:
            self.skipTest("Stream.metrics callback is not yet wired in wranglr.activity.")
        quota_events: list[dict] = []
        collected: list[dict] = []
        stream = activity.Stream(
            lambda _: None,
            usage=quota_events.append,
            metrics=collected.append,
        )
        lines = [
            json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}}),
            json.dumps({
                "type": "turn.completed",
                "usage": {"input_tokens": 400, "cached_input_tokens": 100, "output_tokens": 80},
            }),
            json.dumps({
                "type": "item.completed",
                "item": {"type": "agent_message", "text": "hello"},
            }),
        ]

        async def _run() -> str:
            reader = asyncio.StreamReader()
            reader.feed_data(("\n".join(lines) + "\n").encode("utf-8"))
            reader.feed_eof()
            return await stream.read(reader)

        reply = asyncio.run(_run())
        self.assertEqual(reply, "hello")
        self.assertEqual(len(quota_events), 1)
        self.assertEqual(
            collected,
            [{"input_tokens": 400, "output_tokens": 80, "cached_tokens": 100}],
        )


class RecordAndStatsTests(unittest.TestCase):
    def test_estimate_cost_respects_rates_and_missing_fields(self) -> None:
        provider = FakeProvider("codex", input_price=2.0, output_price=8.0)
        est = economics.estimate_cost({"input_tokens": 500_000, "output_tokens": 250_000}, provider)
        self.assertAlmostEqual(est, 3.0)

        free_provider = FakeProvider("local", input_price=0.0, output_price=0.0)
        self.assertEqual(
            economics.estimate_cost({"input_tokens": 1000, "output_tokens": 500}, free_provider),
            0.0,
        )

        partial_provider = FakeProvider("partial", input_price=2.0, output_price=None)
        self.assertIsNone(
            economics.estimate_cost({"input_tokens": 1000, "output_tokens": 100}, partial_provider)
        )
        self.assertAlmostEqual(
            economics.estimate_cost({"input_tokens": 1000, "output_tokens": 0}, partial_provider),
            0.002,
        )
        self.assertIsNone(economics.estimate_cost({}, provider))

    def test_record_appends_serializable_dict_and_stats_separates_reported_and_estimated(self) -> None:
        project = Project(Path("/tmp/sample"), lead="claude")
        child = Job(provider="codex", title="Subtask", task="check")
        worker = Job(provider="codex", title="Worker", task="edit", children=[child])
        turn = Turn(request="Build feature", lead="claude", jobs=[worker])
        project.turns.append(turn)

        providers = {
            "claude": FakeProvider("claude", input_price=3.0, output_price=15.0),
            "codex": FakeProvider("codex", input_price=2.0, output_price=8.0),
            "agy": FakeProvider("agy"),
        }

        rec1 = economics.record(
            turn,
            "claude",
            {"input_tokens": 2000, "output_tokens": 500, "cached_tokens": 1000, "cost_usd": 0.025, "junk": 99},
            elapsed=4.5,
            failed=False,
            providers=providers,
        )
        rec2 = economics.record(
            worker,
            "codex",
            {"input_tokens": 5000, "output_tokens": 1000},
            elapsed=6.0,
            failed=False,
        )
        rec3 = economics.record(
            child,
            "codex",
            {"input_tokens": 1000, "output_tokens": 200},
            elapsed=2.5,
            failed=True,
        )
        rec4 = economics.record(
            turn,
            "agy",
            {},
            elapsed=1.0,
            failed=False,
        )

        self.assertNotIn("junk", rec1)
        self.assertNotIn("estimated_cost_usd", rec1)
        json.dumps([rec1, rec2, rec3, rec4])
        self.assertEqual(len(turn.calls), 2)
        self.assertEqual(len(worker.calls), 1)
        self.assertEqual(len(child.calls), 1)

        summary = economics.stats(project, providers=providers)
        lines = summary.splitlines()
        self.assertGreaterEqual(len(lines), 4)
        self.assertIn("4 calls, 1 failed, 14.0s", lines[0])
        self.assertIn("claude: 1 call (0 failed), 4.5s", summary)
        self.assertIn("$0.0250 reported", summary)
        self.assertIn("codex: 2 calls (1 failed), 8.5s", summary)
        self.assertIn("~$0.0216 est.", summary)
        self.assertIn("agy: 1 call (0 failed), 1.0s | tokens: n/a | cost: n/a", summary)
        self.assertIn("$0.0250 reported + ~$0.0216 est.", summary)

    def test_stats_empty_project(self) -> None:
        project = Project(Path("/tmp/empty"), lead="claude")
        self.assertEqual(economics.stats(project), "No provider calls recorded yet.")


class ChooseProviderTests(unittest.TestCase):
    def test_empty_and_single_candidate(self) -> None:
        with self.assertRaises(ValueError):
            economics.choose([], {}, {}, None)
        self.assertEqual(economics.choose(["codex"], {}, {}, None), "codex")

    def test_picks_cheaper_provider_by_rates_and_respects_candidates(self) -> None:
        providers = {
            "opus": FakeProvider("opus", input_price=15.0, output_price=75.0),
            "sonnet": FakeProvider("sonnet", input_price=3.0, output_price=15.0),
            "mini": FakeProvider("mini", input_price=0.25, output_price=1.0),
        }
        chosen = economics.choose(["opus", "sonnet"], providers, {}, None)
        self.assertEqual(chosen, "sonnet")

    def test_picks_cheaper_provider_from_history_without_rates(self) -> None:
        project = Project(Path("/tmp/hist"), lead="a")
        turn = Turn(request="Work", lead="a")
        project.turns.append(turn)
        economics.record(turn, "a", {"cost_usd": 0.12}, elapsed=5.0, failed=False)
        economics.record(turn, "a", {"cost_usd": 0.10}, elapsed=5.0, failed=False)
        economics.record(turn, "b", {"cost_usd": 0.015}, elapsed=4.0, failed=False)
        economics.record(turn, "b", {"cost_usd": 0.02}, elapsed=4.0, failed=False)

        chosen = economics.choose(["a", "b"], {}, {}, project)
        self.assertEqual(chosen, "b")

    def test_handles_none_capacity_and_avoids_exhausted_or_low_quota(self) -> None:
        providers = {
            "exhausted": FakeProvider("exhausted", input_price=0.1, output_price=0.2),
            "unknown_q": FakeProvider("unknown_q", input_price=3.0, output_price=15.0),
        }
        usage = {
            "exhausted": FakeUsage(capacity=0.0),
            "unknown_q": FakeUsage(capacity=None),
        }
        self.assertEqual(economics.choose(["exhausted", "unknown_q"], providers, usage, None), "unknown_q")

        usage_pct = {
            "low_q": FakeUsage(capacity=5),
            "full_q": FakeUsage(capacity=90),
        }
        self.assertEqual(economics.choose(["low_q", "full_q"], {}, usage_pct, None), "full_q")

    def test_avoids_unhealthy_cheap_provider(self) -> None:
        project = Project(Path("/tmp/rel"), lead="cheap")
        turn = Turn(request="Task", lead="cheap")
        project.turns.append(turn)
        for _ in range(3):
            economics.record(turn, "cheap", {"cost_usd": 0.002}, elapsed=2.0, failed=True)
            economics.record(turn, "steady", {"cost_usd": 0.05}, elapsed=3.0, failed=False)

        providers = {
            "cheap": FakeProvider("cheap", input_price=0.2, output_price=0.8),
            "steady": FakeProvider("steady", input_price=3.0, output_price=15.0),
        }
        self.assertEqual(economics.choose(["cheap", "steady"], providers, {}, project, priority="low"), "steady")
        self.assertEqual(economics.choose(["cheap", "steady"], providers, {}, project, priority="high"), "steady")

    def test_priority_shifts_cost_versus_reliability_and_quota(self) -> None:
        project = Project(Path("/tmp/prio"), lead="cheap")
        turn = Turn(request="Batch", lead="cheap")
        project.turns.append(turn)
        for idx in range(10):
            economics.record(turn, "cheap", {"cost_usd": 0.004}, elapsed=2.0, failed=(idx < 2))
            economics.record(turn, "solid", {"cost_usd": 0.09}, elapsed=2.0, failed=False)

        usage = {
            "cheap": FakeUsage(capacity=0.75),
            "solid": FakeUsage(capacity=0.95),
        }
        self.assertEqual(economics.choose(["cheap", "solid"], {}, usage, project, priority="low"), "cheap")
        self.assertEqual(economics.choose(["cheap", "solid"], {}, usage, project, priority="high"), "solid")

    def test_all_exhausted_still_returns_best_candidate(self) -> None:
        usage = {
            "a": FakeUsage(capacity=0.0, limited=True),
            "b": FakeUsage(capacity=0.0, limited=True),
        }
        providers = {
            "a": FakeProvider("a", input_price=10.0, output_price=30.0),
            "b": FakeProvider("b", input_price=1.0, output_price=3.0),
        }
        self.assertEqual(economics.choose(["a", "b"], providers, usage, None), "b")


if __name__ == "__main__":
    unittest.main()
