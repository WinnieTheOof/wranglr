"""Unit tests for wranglr.specialists."""

from __future__ import annotations

import copy
from types import SimpleNamespace
import unittest

from wranglr import specialists


class TestHireFireDescribe(unittest.TestCase):
    def test_hire_fire_and_describe(self) -> None:
        project = SimpleNamespace(team={})
        available = {"local": 2, "cloud": True, "off": 0}

        self.assertIn("0/8", specialists.describe(project))

        specialists.hire(project, "backend", "local", "  API and DB  ", available)
        specialists.hire(project, "frontend", "cloud", "UI components", available)

        self.assertEqual(
            project.team,
            {
                "backend": {"provider": "local", "role": "API and DB"},
                "frontend": {"provider": "cloud", "role": "UI components"},
            },
        )

        report = specialists.describe(project)
        self.assertIn("2/8", report)
        self.assertIn("backend [local]: API and DB", report)
        self.assertIn("frontend [cloud]: UI components", report)
        self.assertLess(report.index("backend"), report.index("frontend"))

        specialists.fire(project, "backend")
        self.assertEqual(list(project.team.keys()), ["frontend"])

        with self.assertRaises(ValueError):
            specialists.fire(project, "backend")

    def test_hire_initializes_none_team(self) -> None:
        project = SimpleNamespace(team=None)
        self.assertIn("0/8", specialists.describe(project))
        specialists.hire(project, "ops", "local", "Deployments", {"local": {"slots": 1}})
        self.assertEqual(project.team, {"ops": {"provider": "local", "role": "Deployments"}})

    def test_hire_validation(self) -> None:
        project = SimpleNamespace(team={})
        available = {
            "local": 1,
            "disabled_zero": 0,
            "disabled_bool": False,
            "disabled_dict": {"enabled": False, "slots": 2},
            "disabled_slots": {"slots": 0},
        }

        for bad_name in ("", "Backend", "1backend", "-backend", "_backend", "a" * 25, "a b", "ok\n"):
            with self.assertRaises(ValueError, msg=f"name={bad_name!r}"):
                specialists.hire(project, bad_name, "local", "Valid role", available)

        for bad_role in ("", "   ", "line1\nline2", "x" * (specialists.MAX_ROLE_LEN + 1)):
            with self.assertRaises(ValueError, msg=f"role={bad_role!r}"):
                specialists.hire(project, "ok", "local", bad_role, available)

        for bad_provider in ("missing", "disabled_zero", "disabled_bool", "disabled_dict", "disabled_slots"):
            with self.assertRaises(ValueError, msg=f"provider={bad_provider!r}"):
                specialists.hire(project, "ok", bad_provider, "Valid role", available)

        self.assertEqual(project.team, {})

    def test_hire_no_duplicate_and_max_eight(self) -> None:
        project = SimpleNamespace(team={})
        available = {"local": 2}
        for i in range(specialists.MAX_SPECIALISTS):
            specialists.hire(project, f"spec_{i}", "local", f"Role {i}", available)

        with self.assertRaises(ValueError):
            specialists.hire(project, "spec_0", "local", "Overwrite", available)

        with self.assertRaises(ValueError):
            specialists.hire(project, "spec_8", "local", "Too many", available)

        specialists.fire(project, "spec_0")
        specialists.hire(project, "spec_8", "local", "Replacement", available)
        self.assertEqual(len(project.team), specialists.MAX_SPECIALISTS)


class TestPrepare(unittest.TestCase):
    def test_prepare_hires_normalizes_and_leaves_normal_tasks_untouched(self) -> None:
        plan = {
            "goal": "Ship v1",
            "hire": [{"name": "backend", "provider": "local", "role": "API and DB"}],
            "tasks": [
                {"specialist": "backend", "task": "Check indexes"},
                {"title": "docs", "role": "worker", "provider": "cloud", "task": "Update README"},
            ],
        }
        team = {"frontend": {"provider": "cloud", "role": "UI"}}
        slots = {"local": 2, "cloud": 1}

        plan_before = copy.deepcopy(plan)
        team_before = copy.deepcopy(team)
        slots_before = copy.deepcopy(slots)

        norm_plan, updated_team = specialists.prepare(plan, team, slots)

        self.assertEqual(plan, plan_before)
        self.assertEqual(team, team_before)
        self.assertEqual(slots, slots_before)

        self.assertNotIn("hire", norm_plan)
        self.assertEqual(norm_plan["goal"], "Ship v1")
        self.assertEqual(
            updated_team,
            {
                "frontend": {"provider": "cloud", "role": "UI"},
                "backend": {"provider": "local", "role": "API and DB"},
            },
        )
        self.assertEqual(
            norm_plan["tasks"][0],
            {
                "specialist": "backend",
                "title": "backend",
                "role": "lead",
                "provider": "local",
                "task": "Check indexes. Role: API and DB.",
            },
        )
        self.assertEqual(
            norm_plan["tasks"][1],
            {"title": "docs", "role": "worker", "provider": "cloud", "task": "Update README"},
        )

        # Mutating returned copies does not affect inputs.
        norm_plan["tasks"][1]["title"] = "changed"
        updated_team["frontend"]["role"] = "changed"
        self.assertEqual(plan["tasks"][1]["title"], "docs")
        self.assertEqual(team["frontend"]["role"], "UI")

    def test_prepare_allows_consistent_explicit_fields_and_multiple_providers(self) -> None:
        team = {
            "backend": {"provider": "local", "role": "API and DB"},
            "frontend": {"provider": "cloud", "role": "Web UI"},
        }
        plan = {
            "tasks": [
                {
                    "specialist": "backend",
                    "title": "DB Audit",
                    "role": "lead",
                    "provider": "local",
                    "task": "Check indexes.",
                    "permissions": ["local"],
                },
                {"specialist": "frontend", "task": "Audit forms"},
            ]
        }
        norm_plan, updated_team = specialists.prepare(plan, team, {"local": 1, "cloud": 1})
        self.assertEqual(updated_team, team)
        self.assertEqual(norm_plan["tasks"][0]["title"], "DB Audit")
        self.assertEqual(norm_plan["tasks"][0]["task"], "Check indexes. Role: API and DB.")
        self.assertEqual(norm_plan["tasks"][1]["provider"], "cloud")
        self.assertEqual(norm_plan["tasks"][1]["role"], "lead")

    def test_prepare_allows_unused_specialist_on_disabled_provider(self) -> None:
        team = {
            "backend": {"provider": "local", "role": "API"},
            "ml": {"provider": "gpu", "role": "Training"},
        }
        plan = {"tasks": [{"specialist": "backend", "task": "Fix query"}]}
        norm_plan, updated_team = specialists.prepare(plan, team, {"local": 1, "gpu": 0})
        self.assertEqual(len(norm_plan["tasks"]), 1)
        self.assertEqual(updated_team, team)

    def test_prepare_rejects_duplicate_and_max_hires(self) -> None:
        team = {"backend": {"provider": "local", "role": "API"}}
        slots = {"local": 2}

        with self.assertRaises(ValueError):
            specialists.prepare(
                {"hire": [{"name": "backend", "provider": "local", "role": "New"}]},
                team,
                slots,
            )

        with self.assertRaises(ValueError):
            specialists.prepare(
                {
                    "hire": [
                        {"name": "auth", "provider": "local", "role": "Auth"},
                        {"name": "auth", "provider": "local", "role": "Auth 2"},
                    ]
                },
                {},
                slots,
            )

        full_team = {f"s{i}": {"provider": "local", "role": f"R{i}"} for i in range(8)}
        with self.assertRaises(ValueError):
            specialists.prepare(
                {"hire": [{"name": "s8", "provider": "local", "role": "Overflow"}]},
                full_team,
                slots,
            )

    def test_prepare_rejects_disabled_provider_and_inconsistent_assignments(self) -> None:
        team = {"backend": {"provider": "local", "role": "API"}}

        with self.assertRaises(ValueError):
            specialists.prepare(
                {"hire": [{"name": "ui", "provider": "cloud", "role": "UI"}]},
                {},
                {"local": 1, "cloud": 0},
            )

        with self.assertRaises(ValueError):
            specialists.prepare(
                {"tasks": [{"specialist": "backend", "task": "Check"}]},
                team,
                {"local": 0},
            )

        with self.assertRaises(ValueError):
            specialists.prepare(
                {"tasks": [{"specialist": "backend", "provider": "cloud", "task": "Check"}]},
                team,
                {"local": 1, "cloud": 1},
            )

        with self.assertRaises(ValueError):
            specialists.prepare(
                {"tasks": [{"specialist": "backend", "role": "worker", "task": "Check"}]},
                team,
                {"local": 1},
            )

        with self.assertRaises(ValueError):
            specialists.prepare(
                {"tasks": [{"specialist": "ghost", "task": "Check"}]},
                team,
                {"local": 1},
            )

    def test_prepare_rejects_duplicate_specialist_in_batch(self) -> None:
        team = {"backend": {"provider": "local", "role": "API"}}
        plan = {
            "tasks": [
                {"specialist": "backend", "task": "First"},
                {"specialist": "backend", "task": "Second"},
            ]
        }
        with self.assertRaises(ValueError):
            specialists.prepare(plan, team, {"local": 2})

    def test_prepare_rejects_cross_provider_permissions(self) -> None:
        team = {"backend": {"provider": "local", "role": "API"}}
        slots = {"local": 2, "cloud": 2}

        bad_plans = [
            {"cross_provider": True, "tasks": [{"specialist": "backend", "task": "Check"}]},
            {"permissions": {"backend": ["cloud"]}, "tasks": [{"specialist": "backend", "task": "Check"}]},
            {"tasks": [{"specialist": "backend", "task": "Check", "cross_provider": True}]},
            {"tasks": [{"specialist": "backend", "task": "Check", "providers": ["local", "cloud"]}]},
            {"tasks": [{"specialist": "backend", "task": "Check", "allowed_providers": ["cloud"]}]},
            {"tasks": [{"specialist": "backend", "task": "Check", "slots": {"cloud": 1}}]},
            {"tasks": [{"specialist": "backend", "task": "Check", "permissions": ["cloud"]}]},
            {"tasks": [{"specialist": "backend", "task": "Check", "permissions": {"cloud": True}}]},
            {"tasks": [{"specialist": "backend", "task": "Check", "permissions": {"providers": ["cloud"]}}]},
            {"tasks": [{"specialist": "backend", "task": "Check", "permissions": "*"}]},
            {
                "hire": [
                    {
                        "name": "auth",
                        "provider": "local",
                        "role": "Auth",
                        "permissions": ["cloud"],
                    }
                ]
            },
        ]
        for bad_plan in bad_plans:
            with self.assertRaises(ValueError, msg=f"plan={bad_plan!r}"):
                specialists.prepare(bad_plan, team, slots)

    def test_prepare_rejects_malformed_inputs(self) -> None:
        with self.assertRaises(ValueError):
            specialists.prepare([], {}, {"local": 1})  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            specialists.prepare({}, [], {"local": 1})  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            specialists.prepare({}, {}, {"local": True})  # type: ignore[dict-item]
        with self.assertRaises(ValueError):
            specialists.prepare({"hire": "bad"}, {}, {"local": 1})
        with self.assertRaises(ValueError):
            specialists.prepare({"tasks": "bad"}, {}, {"local": 1})
        with self.assertRaises(ValueError):
            specialists.prepare(
                {"tasks": [{"specialist": "backend", "task": "   "}]},
                {"backend": {"provider": "local", "role": "API"}},
                {"local": 1},
            )


if __name__ == "__main__":
    unittest.main()
