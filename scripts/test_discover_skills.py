#!/usr/bin/env python3
"""Unit tests for scripts/discover-skills.py and scripts/add-discovered-skills.py."""

import importlib.util
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS_DIR / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


discover = _load("discover_skills_testmod", "discover-skills.py")
adder = _load("add_discovered_skills_testmod", "add-discovered-skills.py")


class DiscoverSkillsTests(unittest.TestCase):
    def test_yaml_value_handles_plain_quoted_block_and_unflagged_multiline(self):
        text = (
            "---\r\n"
            "name: my-skill\r\n"
            "description: first line\r\n"
            "  continues on second line\r\n"
            "notes: >-\r\n"
            "  folded block\r\n"
            "  scalar text\r\n"
            "other: \"quoted value\"\r\n"
            "---\r\n"
            "Body instructions for running this skill cleanly and safely.\r\n"
        )
        block, body = discover.split_frontmatter_and_body(text)
        self.assertEqual(discover._yaml_value(block, "name"), "my-skill")
        self.assertEqual(
            discover._yaml_value(block, "description"),
            "first line continues on second line",
        )
        self.assertEqual(discover._yaml_value(block, "notes"), "folded block scalar text")
        self.assertEqual(discover._yaml_value(block, "other"), "quoted value")
        self.assertTrue(body.startswith("Body instructions"))

    def test_publishable_path_excludes_testdata_and_fixtures(self):
        self.assertFalse(discover.publishable_path("testdata/sample/SKILL.md"))
        self.assertFalse(discover.publishable_path("pkg/fixtures/bad/SKILL.md"))
        self.assertFalse(discover.publishable_path("src/__tests__/SKILL.md"))
        self.assertTrue(discover.publishable_path("skills/playwright-helper/SKILL.md"))
        self.assertTrue(discover.publishable_path("SKILL.md"))

    def test_freshness_and_quality_gate(self):
        now = datetime(2026, 12, 26, tzinfo=timezone.utc)
        recent = (now - timedelta(days=5)).isoformat()
        stale = (now - timedelta(days=240)).isoformat()
        self.assertTrue(discover.is_fresh(recent, max_age_days=14, now=now))
        self.assertFalse(discover.is_fresh(stale, max_age_days=180, now=now))
        self.assertFalse(discover.is_fresh(None, max_age_days=180, now=now))
        self.assertTrue(discover.is_fresh(None, max_age_days=0, now=now))

        good_score = discover.compute_quality_score(
            stars=500, pushed_at=recent, license_spdx="MIT",
            desc="A comprehensive testing workflow for Playwright E2E suites.",
            body_len=800, risk_flags=[], now=now,
        )
        weak_score = discover.compute_quality_score(
            stars=5, pushed_at=stale, license_spdx="NOASSERTION",
            desc="Short", body_len=20, risk_flags=["curl|sh"], now=now,
        )
        self.assertGreater(good_score, weak_score)
        self.assertEqual(
            discover.check_quality_gate(
                desc="A comprehensive testing workflow for Playwright E2E suites.",
                body_len=800, license_spdx="MIT", quality_score=good_score,
                require_license=True, min_quality_score=40,
            ),
            [],
        )
        failures = discover.check_quality_gate(
            desc="Short", body_len=20, license_spdx="NOASSERTION",
            quality_score=weak_score, require_license=True, min_quality_score=40,
        )
        self.assertIn("description<20", failures)
        self.assertIn("body<80", failures)
        self.assertIn("missing-license", failures)
        self.assertIn("quality<40", failures)

    def test_load_known_sources_dedupes_seed_and_registry(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            seed = p / "seed.json"
            ing = p / "ingested.json"
            disc = p / "discovered.json"
            seed.write_text(json.dumps([{"slug": "acme/one", "source_repo": "Acme/RepoOne"}]))
            ing.write_text(json.dumps([{"slug": "beta/two", "source_repo": "Beta/RepoTwo"}]))
            disc.write_text(json.dumps([{"slug": "gamma/three", "source_repo": "Gamma/RepoThree"}]))

            known = discover.load_known_sources(seed, ing, disc, include_registry=True)
            self.assertIn("acme/repoone", known["seed_repos"])
            self.assertIn("beta/repotwo", known["registry_repos"])
            self.assertIn("gamma/repothree", known["registry_repos"])
            self.assertIn("beta/two", known["all_slugs"])

    def test_eval_queue_excludes_flagged_and_matches_suites(self):
        entries = [
            {
                "repo": "acme/playwright-dbg",
                "owner": "acme",
                "skill_name": "debug-helper",
                "description": "Systematic debugging and pytest bug triage workflow.",
                "category": "testing",
                "stars": 300,
                "quality_score": 78,
                "risk_flags": [],
            },
            {
                "repo": "evil/risky",
                "owner": "evil",
                "skill_name": "sketchy-skill",
                "description": "Runs curl pipe sh to install binaries.",
                "category": "devops",
                "stars": 999,
                "quality_score": 50,
                "risk_flags": ["curl|sh"],
            },
        ]
        queue = discover.build_eval_queue(entries, available_suites=["debug-basics", "spec-parse"])
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue[0]["slug"], "acme/debug-helper")
        self.assertEqual(queue[0]["suggested_suites"], ["debug-basics"])
        self.assertIn("skillrank eval acme/debug-helper --suite debug-basics", queue[0]["eval_command"])

    def test_merge_candidates_enforces_quality_flag_and_dedupe(self):
        seed = [{"slug": "acme/existing", "source_repo": "acme/repo-existing", "subpath": "skills/a"}]
        entries = [
            {
                "repo": "acme/new-good", "owner": "acme", "skill_name": "good",
                "description": "Clean high quality skill description for frontend react.",
                "subpath": "skills/good", "source_url": "https://github.com/acme/new-good",
                "stars": 120, "quality_score": 70, "risk_flags": [],
            },
            {
                "repo": "acme/new-lowq", "owner": "acme", "skill_name": "lowq",
                "description": "Low quality entry below floor.",
                "subpath": "", "source_url": "https://github.com/acme/new-lowq",
                "stars": 120, "quality_score": 15, "risk_flags": [],
            },
            {
                "repo": "acme/new-flagged", "owner": "acme", "skill_name": "flagged",
                "description": "Flagged entry must be held back.",
                "subpath": "", "source_url": "https://github.com/acme/new-flagged",
                "stars": 500, "quality_score": 60, "risk_flags": ["curl|sh"],
            },
            {
                "repo": "ACME/REPO-EXISTING", "owner": "other", "skill_name": "dup-pair",
                "description": "Case-insensitive repo/subpath duplicate.",
                "subpath": "SKILLS/A", "source_url": "https://github.com/acme/repo-existing",
                "stars": 400, "quality_score": 80, "risk_flags": [],
            },
        ]
        added, per_repo, skipped_flagged, skipped_quality = adder.merge_candidates(
            entries, seed, min_stars=20, min_quality_score=30, include_flagged=False
        )
        self.assertEqual([a["slug"] for a in added], ["acme/good"])
        self.assertEqual(len(per_repo), 1)
        self.assertEqual(skipped_flagged, 1)
        self.assertEqual(skipped_quality, 1)

    def test_render_markdown_summary_includes_metrics_and_queue(self):
        report = {
            "generated_at": "2026-12-26T00:00:00+00:00",
            "min_stars": 20, "since_days": 14, "max_age_days": 180,
            "min_quality_score": 30, "repos_searched": 100, "repos_new": 10,
            "skipped_existing_registry": 3, "collections_skipped": ["a/awesome-skills"],
            "skills_rejected_quality": 2, "skills_found": 5, "skills_flagged": 1,
            "inspect_failures": [],
            "entries": [{
                "repo": "evil/r", "owner": "evil", "skill_name": "s",
                "risk_flags": ["curl|sh"],
            }],
        }
        queue = [{
            "slug": "acme/good", "stars": 200, "quality_score": 80,
            "suggested_suites": ["debug-basics"],
            "eval_command": "skillrank eval acme/good --suite debug-basics --trials 3",
        }]
        md = discover.render_markdown_summary(report, eval_queue=queue)
        self.assertIn("Rolling Skill Discovery", md)
        self.assertIn("Skipped (already in registry/queue) | 3", md)
        self.assertIn("acme/good", md)
        self.assertIn("evil/s", md)


if __name__ == "__main__":
    unittest.main()
