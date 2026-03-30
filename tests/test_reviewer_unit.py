import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

# Adjust sys.path to import from parent directory
import sys
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from reviewer import PlanReviewer, TokenBudgetManager, ConfidenceSignals, ConfidenceEngine

class TestReviewer(unittest.TestCase):
    def setUp(self):
        self.workspace = tempfile.mkdtemp()
        self.plans_dir = Path(self.workspace) / "plans"
        self.reports_dir = Path(self.workspace) / "reports"
        self.plans_dir.mkdir()
        self.reports_dir.mkdir()
        
        # Original plan mock
        self.plan = {
            "test_id": "tc123",
            "url": "https://example.com",
            "steps": [
                {"action": "navigate", "url": "https://example.com", "_step_id": "s1"},
                {"action": "fill", "value": "wrong_val", "_step_id": "s2"},
                {"action": "click", "selector": {"value": "btn"}, "_step_id": "s3"}
            ],
            "assertions": [
                {"type": "url_equals", "value": "dashboard"}
            ]
        }
        self.plan_path = self.plans_dir / "tc123_plan.json"
        with open(self.plan_path, "w") as f:
            json.dump(self.plan, f)

    def tearDown(self):
        shutil.rmtree(self.workspace)

    def test_apply_patch_fix_value(self):
        db_mock = MagicMock()
        ai_mock = MagicMock()
        reviewer = PlanReviewer(db_mock, ai_mock)

        decision = {
            "test_id": "tc123",
            "type": "fix_value",
            "target_step_id": "s2",
            "new_value": "correct_val"
        }

        reviewer._apply_patch(str(self.plan_path), decision)

        with open(self.plan_path, "r") as f:
            updated = json.load(f)

        self.assertEqual(updated["_review_count"], 1)
        self.assertEqual(updated["steps"][1]["value"], "correct_val")
        self.assertEqual(updated["steps"][1]["_step_id"], "s2")

    def test_apply_patch_add_wait(self):
        db_mock = MagicMock()
        ai_mock = MagicMock()
        reviewer = PlanReviewer(db_mock, ai_mock)

        decision = {
            "test_id": "tc123",
            "type": "add_wait",
            "target_step_id": "s2",
            "duration": 5000
        }

        reviewer._apply_patch(str(self.plan_path), decision)

        with open(self.plan_path, "r") as f:
            updated = json.load(f)

        # wait step is inserted AFTER s2, which was index 1 -> so index 2
        self.assertEqual(len(updated["steps"]), 4)
        self.assertEqual(updated["steps"][2]["action"], "wait")
        self.assertEqual(updated["steps"][2]["duration"], 5000)

    def test_backup_retention(self):
        db_mock = MagicMock()
        ai_mock = MagicMock()
        reviewer = PlanReviewer(db_mock, ai_mock)
        reviewer.max_backups = 2
        
        # trigger 3 backups
        reviewer._backup_plan(str(self.plan_path))
        import time
        time.sleep(0.01)
        reviewer._backup_plan(str(self.plan_path))
        time.sleep(0.01)
        reviewer._backup_plan(str(self.plan_path))

        backups_dir = self.plans_dir / "backups"
        backups = list(backups_dir.glob("tc123_*.json"))
        
        # should only keep 2
        self.assertEqual(len(backups), 2)

    def test_confidence_engine(self):
        db_mock = MagicMock()
        engine = ConfidenceEngine(db_mock)
        
        failure = {
            "status": "fail",
            "error": "element not found timeout exceeded",
            "passive_errors": {
                "console_errors": [{"text": "403 Forbidden"}]
            }
        }
        all_failures = [failure, {"route": "/login"}, {"route": "/login"}]
        
        score = engine.compute_confidence(failure, all_failures, route="/login")
        # S1 error determinism: "element not found" matches DETERMINISTIC -> 0.25
        # S2 nav graph: no url_contains assertion -> neutral 0.10
        # S3 semantic DB: no visited_urls in failure, DB returns empty -> 0.08
        # S4 console errors: {"text": "403 Forbidden"} contains "403" -> 0.15
        # S5 cross-test: 2 failures on /login route -> 0.15
        # total expected = 0.73
        self.assertAlmostEqual(score, 0.73)

    def test_parse_decisions(self):
        db_mock = MagicMock()
        ai_mock = MagicMock()
        reviewer = PlanReviewer(db_mock, ai_mock)
        
        # Test 1: Clean JSON
        res1 = reviewer._parse_decisions('[{"test_id": "tc1"}]')
        self.assertEqual(res1[0]["test_id"], "tc1")
        
        # Test 2: Regex extraction (Markdown prose wrapper)
        raw = '```json\n[\n  {"test_id": "tc2"}\n]\n```\nSome prose'
        res2 = reviewer._parse_decisions(raw)
        self.assertEqual(res2[0]["test_id"], "tc2")

if __name__ == '__main__':
    unittest.main()
