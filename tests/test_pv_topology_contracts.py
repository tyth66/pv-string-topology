"""Tests for centralized issue and correction contract rules."""

import re
import unittest
from pathlib import Path

import pv_topology.automation.runner as auto_runner
from pv_topology.topology.corrections import correction_key, review_issues
from pv_topology.workflow.units import DECISIONS as UNIT_DECISIONS_LEGACY, ROLES as UNIT_ROLES_LEGACY
import pv_topology.automation.tasks as automation_tasks
from pv_topology.contracts.issues import (
    ACCESS_REVIEW_TYPES,
    CORRECTION_TYPES,
    DEFER_AFTER_REVIEW_TYPES,
    ELECTRICAL_ISSUE_FIELDS,
    GENERIC_REVIEW_TYPES,
    HANDLED_ISSUE_TYPES,
    IGNORED_ISSUE_TYPES,
    NON_DEFERRABLE_ISSUE_TYPES,
    issue_can_defer,
)
from pv_topology.contracts.units import EXTRACTION_ROLES, UNIT_DECISIONS, UNIT_ROLES


class IssueCorrectionContractTests(unittest.TestCase):
    def test_unit_roles_and_decisions_have_one_contract_source(self):
        self.assertEqual(UNIT_ROLES_LEGACY, UNIT_ROLES)
        self.assertEqual(UNIT_DECISIONS_LEGACY, UNIT_DECISIONS)
        self.assertEqual(auto_runner.ROLES, UNIT_ROLES)
        self.assertEqual(auto_runner.EXTRACTION_ROLES, EXTRACTION_ROLES)
        self.assertEqual(automation_tasks.UNIT_ROLES, UNIT_ROLES)
        self.assertEqual(automation_tasks.EXTRACTION_ROLES, EXTRACTION_ROLES)
        self.assertEqual(automation_tasks.DECISIONS, UNIT_DECISIONS)

    def test_auto_policy_sets_use_the_shared_registry(self):
        self.assertEqual(auto_runner.ACCESS_REVIEW_TYPES, ACCESS_REVIEW_TYPES)
        self.assertEqual(auto_runner.DEFER_AFTER_REVIEW_TYPES, DEFER_AFTER_REVIEW_TYPES)
        self.assertEqual(auto_runner.ELECTRICAL_FIELDS, ELECTRICAL_ISSUE_FIELDS)
        self.assertEqual(auto_runner.GENERIC_REVIEW_TYPES, GENERIC_REVIEW_TYPES)
        self.assertEqual(auto_runner.HANDLED_ISSUE_TYPES, HANDLED_ISSUE_TYPES)
        self.assertEqual(auto_runner.IGNORED_ISSUE_TYPES, IGNORED_ISSUE_TYPES)
        self.assertIn("unclassified", NON_DEFERRABLE_ISSUE_TYPES)

    def test_defer_rule_is_shared_by_review_issues(self):
        self.assertFalse(issue_can_defer("unclassified"))
        self.assertFalse(issue_can_defer("unit_failed"))
        self.assertTrue(issue_can_defer("missing_label"))
        reviewed = review_issues([
            {"type": "unclassified", "description": "pending", "unit_id": "P1"},
            {"type": "missing_label", "description": "label", "region_id": "P1-R1", "route_id": "R1"},
        ], [], {})
        by_type = {issue["type"]: issue for issue in reviewed["issues"]}
        self.assertFalse(by_type["unclassified"]["can_defer"])
        self.assertTrue(by_type["missing_label"]["can_defer"])

    def test_correction_key_covers_the_registered_correction_types(self):
        self.assertEqual(CORRECTION_TYPES, {"unresolved", "label", "route", "access_row", "electrical",
                                             "continuation"})
        self.assertEqual(correction_key({"type": "unresolved", "issue_id": "i1"}), ("unresolved", "i1"))
        self.assertEqual(correction_key({"type": "continuation", "from_route_id": "a", "to_route_id": "b"}),
                         ("continuation", "a", "b"))
        self.assertEqual(correction_key({"type": "access_row", "region_id": "r", "row_id": "w"}),
                         ("access_row", "r", "w"))
        for kind in ("label", "route", "electrical"):
            self.assertEqual(correction_key({"type": kind, "region_id": "r", "route_id": "x"}),
                             (kind, "r", "x"))
        with self.assertRaisesRegex(ValueError, "Unknown correction type"):
            correction_key({"type": "not-a-change"})


class DocumentationAndPackagingTests(unittest.TestCase):
    root = Path(__file__).resolve().parents[1]

    def test_documentation_links_and_core_terms_stay_consistent(self):
        documents = (self.root / "README.md", self.root / "docs" / "光伏电气拓扑提取架构.md")
        for source in documents:
            text = source.read_text(encoding="utf-8")
            missing = [target for target in re.findall(r"\[[^\]]*\]\(([^)]+)\)", text)
                       if not target.startswith(("http:", "https:", "#"))
                       and not (source.parent / target).resolve().exists()]
            self.assertEqual(missing, [], source)
        architecture = documents[1].read_text(encoding="utf-8")
        readme = documents[0].read_text(encoding="utf-8")
        self.assertIn("pv_topology/", architecture)
        self.assertIn("TaskStore", architecture)
        self.assertIn("阶段 1", architecture)
        self.assertIn("阶段 2", architecture)
        self.assertNotIn("状态：待评审", architecture)
        self.assertIn("uv sync --frozen --extra mcp --no-install-project", readme)
        self.assertIn("pv_topology", readme)

    def test_pyproject_configures_the_installable_package(self):
        pyproject = (self.root / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn("[build-system]", pyproject)
        self.assertIn('include = ["pv_topology*", "pv_agent*", "pv_service*"]', pyproject)
        self.assertNotIn("package = false", pyproject)
        self.assertIn('testpaths = ["tests"]', pyproject)
        self.assertIn('pythonpath = ["tests"]', pyproject)
        for script in ("pv-topology-mcp", "pv-topology-runner", "pv-topology-benchmark",
                       "pv-topology-eval", "pv-topology-check-api"):
            self.assertIn(script, pyproject)
        self.assertTrue((self.root / "tests").is_dir())
        self.assertFalse((self.root / "scripts").exists())


if __name__ == "__main__":
    unittest.main()
