"""Freeze the public tool/state contract and the review-policy boundary."""

import asyncio
from pathlib import Path
import tempfile
import unittest
from typing import get_args

from mcp_book_review import (NO_PROGRESS_LIMIT, POLICY_VERSION, WORK_META, bounded_work,
                             observation_first_enabled)
from topology_contract import GATES, TASK_VERSION, VERSION, TaskError
from topology_mcp import (DEFAULT_BOOK, ReviewWork, TaskConfig, WholeBookConfig, mcp, merge_task,
                          apply_answer_progress, note_work_attempt, read_artifact_impl)


class ContractBaselineTests(unittest.TestCase):
    def test_tool_surface_and_version_are_frozen(self):
        tools = asyncio.run(mcp.list_tools())
        self.assertEqual(sorted(tool.name for tool in tools),
                         ["advance", "discover", "extract", "finalize", "read_artifact",
                          "view_evidence", "view_evidence_batch"])
        self.assertEqual((VERSION, TASK_VERSION), ("1.0", "2.0"))
        self.assertEqual(GATES, ("scope", "holdout", "independent_holdout", "dc", "electrical", "source_count"))

    def test_review_work_kinds_have_metadata(self):
        kinds = set(get_args(ReviewWork.model_fields["kind"].annotation))
        self.assertEqual(kinds, set(WORK_META))

    def test_policy_fields_are_registered_by_the_server(self):
        self.assertEqual(DEFAULT_BOOK["policy_version"], POLICY_VERSION)
        self.assertTrue(DEFAULT_BOOK["observation_first"])
        self.assertIn("policy_version", WholeBookConfig.model_fields)
        self.assertIn("observation_first", WholeBookConfig.model_fields)
        TaskConfig.model_validate({"review": {"whole_book": {"policy_version": 2, "observation_first": True}}})
        self.assertFalse(observation_first_enabled({"source_first": True, "observation_first": True}))
        self.assertFalse(observation_first_enabled({"source_first": True, "observation_first": True,
                                                    "policy_version": 1}))
        self.assertTrue(observation_first_enabled({"source_first": True, "observation_first": True,
                                                   "policy_version": 2}))

    def test_client_cannot_change_registered_policy(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            task = {"whole_book": dict(DEFAULT_BOOK)}
            for patch in ({"policy_version": 1}, {"observation_first": False}):
                with self.assertRaises(TaskError) as raised:
                    merge_task(directory, task, {"review": {"whole_book": patch}}, {})
                self.assertEqual(raised.exception.code, "invalid_config")

    def test_bounded_work_turns_repeated_evidence_into_a_blocker(self):
        plan = {"kind": "string_checks", "work_id": "w", "work_revision": "r", "requests": [],
                "section": ["guided_strings"], "remaining": 1, "items": []}
        self.assertIs(bounded_work(plan, {}), plan)
        self.assertIs(bounded_work(plan, {"w": {"revision": "r", "count": NO_PROGRESS_LIMIT - 1}}), plan)
        blocked = bounded_work(plan, {"w": {"revision": "r", "count": NO_PROGRESS_LIMIT}})
        self.assertEqual((blocked["kind"], blocked["reason_code"]), ("blocked", "no_new_evidence"))
        pages = {**plan, "kind": "pages"}
        self.assertEqual(bounded_work(pages, {"w": {"revision": "r", "count": NO_PROGRESS_LIMIT}})["kind"],
                         "blocked")
        configuration = {**plan, "kind": "configuration"}
        self.assertIs(bounded_work(configuration, {"w": {"revision": "r", "count": NO_PROGRESS_LIMIT}}),
                      configuration)
        with_requests = {**plan, "requests": [{"kind": "pdf_crops"}]}
        self.assertEqual(bounded_work(with_requests,
                                      {"w": {"revision": "r", "count": NO_PROGRESS_LIMIT}})["kind"],
                         "blocked")

    def test_work_attempts_reset_on_new_input(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            (directory / "result/work").mkdir(parents=True)
            work = {"kind": "string_checks", "work_id": "w", "work_revision": "r"}
            note_work_attempt(directory, work, reset=True)
            note_work_attempt(directory, work, reset=False)
            attempts = (directory / "result/work/work-attempts.json").read_text()
            self.assertIn('"count": 2', attempts)
            note_work_attempt(directory, work, reset=True)
            attempts = (directory / "result/work/work-attempts.json").read_text()
            self.assertIn('"count": 1', attempts)

    def test_guides_are_numbered_and_pageable(self):
        guide = read_artifact_impl("skill", limit=300)
        self.assertTrue(guide["data"][0].startswith("1: ---"))
        workflow = read_artifact_impl("workflow", limit=300)
        self.assertGreaterEqual(workflow["total"], 100)

    def test_answer_progress_stops_repeated_configuration_replies(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            (directory / "result/work").mkdir(parents=True)
            for changed, blocked in ((False, False), (False, True), (None, True), (True, False)):
                answer = {"status": "needs_input", "diagnostics": [],
                          "next_action": {"action": "extract", "fields": ["scope.regions"]}}
                apply_answer_progress(directory, answer, changed=changed)
                self.assertEqual(answer["next_action"] is None, blocked)
                self.assertEqual(answer["stage"], "blocked" if blocked else "scope")


if __name__ == "__main__":
    unittest.main()
