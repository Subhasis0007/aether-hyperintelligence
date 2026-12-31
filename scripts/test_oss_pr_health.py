"""Offline unit and executable CLI tests for the PR report."""
import copy
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import oss_pr_health as reporter


FIXTURE = Path(__file__).with_name("fixtures") / "oss_pr_health.json"


class PRHealthTests(unittest.TestCase):
    def setUp(self):
        self.fixture = json.loads(FIXTURE.read_text())

    def test_counts_and_exact_head(self):
        result = reporter.summarize(self.fixture, [])
        self.assertEqual(result["counts"], {"merged": 1, "closed_unmerged": 1, "open": 1})
        self.assertEqual(result["excluded_count"], 2)
        health = result["pull_requests"][2]["health"]
        self.assertEqual(health["check_count"], 5)
        self.assertEqual(health["failures_needing_investigation"], ["unit"])
        self.assertEqual(health["authorization_or_attention_required"], ["approval"])
        self.assertEqual(health["pending_checks"], ["integration"])
        self.assertEqual(health["reviews"], {
            "approved": ["alice"], "changes_requested": [], "older_head": ["bob"],
        })

    def test_duplicate_and_wrong_author_rejected(self):
        snapshot = copy.deepcopy(self.fixture)
        snapshot["records"].append(snapshot["records"][0])
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            reporter.summarize(snapshot, [])
        snapshot["records"].pop()
        snapshot["records"][0]["pr"]["user"]["login"] = "other"
        with self.assertRaisesRegex(ValueError, "different author"):
            reporter.summarize(snapshot, [])

    @patch.object(reporter, "gh_pages")
    def test_live_pagination_and_head_consistency(self, get):
        record = self.fixture["records"][2]
        pr = record["pr"]
        hit = {"repository_url": "https://api.github.com/repos/upstream/example", "number": pr["number"]}
        get.side_effect = [
            [{"total_count": 1, "incomplete_results": False, "items": [hit]}],
            [pr], [{"check_runs": record["check_runs"]}], [record["statuses"]],
            [record["reviews"][:2], record["reviews"][2:]], [pr],
        ]
        result = reporter.summarize(reporter.fetch("contributor"), [])
        self.assertEqual(result["counts"]["open"], 1)
        self.assertEqual(result["pull_requests"][0]["health"]["reviews"]["approved"], ["alice"])
        self.assertIn(pr["head"]["sha"], get.call_args_list[2].args[0])

    @patch.object(reporter, "gh_pages")
    def test_search_cap_and_incomplete_search(self, get):
        for count, incomplete in [(1001, False), (1, True), (1, False)]:
            get.return_value = [{"total_count": count, "incomplete_results": incomplete, "items": []}]
            with self.assertRaisesRegex(RuntimeError, "incomplete"):
                reporter.fetch("contributor")

    @patch.object(reporter, "shutil")
    @patch.object(reporter, "subprocess")
    def test_get_only_and_failure(self, proc, shutil):
        shutil.which.return_value = "/usr/bin/gh"
        proc.run.return_value.returncode = 1
        with self.assertRaisesRegex(RuntimeError, "GitHub GET failed"):
            reporter.gh_pages("search/issues")
        self.assertIn("GET", proc.run.call_args.args[0])
        self.assertNotIn("POST", proc.run.call_args.args[0])

    def test_decode_consecutive_json_pages(self):
        self.assertEqual(reporter.decode_pages(' {"items":[1]}\n{"items":[2]} '),
                         [{"items": [1]}, {"items": [2]}])
        self.assertEqual(reporter.decode_pages('[1,2]\n\t[3] []'), [[1, 2], [3], []])
        self.assertEqual(reporter.decode_pages('{"x":"\\n"}{"x":2}'),
                         [{"x": "\n"}, {"x": 2}])
        for invalid in ("", "   ", "[1]junk", "[1", "null", "12", '{"x":1}{}x'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                reporter.decode_pages(invalid)

    @patch.object(reporter, "shutil")
    @patch.object(reporter, "subprocess")
    def test_gh_paginate_without_slurp(self, proc, shutil):
        shutil.which.return_value = "/usr/bin/gh"
        proc.run.return_value.returncode = 0
        proc.run.return_value.stdout = '[{"id":1}]\n[{"id":2}]'
        self.assertEqual(reporter.gh_pages("repos/org/repo/pulls"), [[{"id": 1}], [{"id": 2}]])
        command = proc.run.call_args.args[0]
        self.assertIn("--paginate", command)
        self.assertNotIn("--slurp", command)
        self.assertIn("GET", command)

    def test_creation_window_validation(self):
        self.assertEqual(reporter.created_query("2024-02-29", "2024-02-29"),
                         " created:2024-02-29..2024-02-29")
        self.assertEqual(reporter.created_query("2025-01-01", None), " created:>=2025-01-01")
        self.assertEqual(reporter.created_query(None, "2025-01-31"), " created:<=2025-01-31")
        self.assertEqual(reporter.created_query(None, None), "")
        for start, end in [("2025-02-29", None), ("20250101", None),
                           (None, "2025-1-1"), ("2025-03-01", "2025-02-28")]:
            with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                reporter.created_query(start, end)

    @patch.object(reporter, "gh_pages")
    def test_creation_window_in_query_and_output(self, get):
        get.return_value = [{"total_count": 0, "incomplete_results": False, "items": []}]
        result = reporter.summarize(reporter.fetch("contributor", "2026-01-01", "2026-03-31"), [])
        self.assertIn("created:2026-01-01..2026-03-31", get.call_args.kwargs["q"])
        self.assertEqual(result["created_from"], "2026-01-01")
        self.assertEqual(result["created_to"], "2026-03-31")

    def test_fixture_rejects_live_date_bounds(self):
        run = subprocess.run([sys.executable, str(Path(reporter.__file__)), "--fixture", str(FIXTURE),
                              "--created-from", "2026-01-01"], capture_output=True, text=True)
        self.assertEqual(run.returncode, 2)
        self.assertIn("Date bounds apply only", run.stderr)

    def test_real_cli_fixture(self):
        run = subprocess.run([sys.executable, str(Path(reporter.__file__)),
                              "--fixture", str(FIXTURE)], capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout)["counts"]["merged"], 1)


if __name__ == "__main__":
    unittest.main()
