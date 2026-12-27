#!/usr/bin/env python3
"""Discover agent-skill repos on GitHub that aren't in the catalog yet.

Searches GitHub for skill-shaped repos, drops anything already in
web/data/sources.seed.json (and optionally registry/data/ingested.json and
registry/data/discovered.json), verifies each candidate actually ships a real
SKILL.md with valid frontmatter and sufficient instruction content, scores
candidate quality, risk-scans for fetch-and-execute patterns, and optionally
emits a prioritized evaluation queue matched against registry/api/suites.json.

Used two ways:
  - one-off backfills (`--min-stars 20`)
  - the rolling weekly discovery workflow (`.github/workflows/discover.yml`),
    which updates one draft PR instead of piling up weekly drafts.

Auth: needs a GitHub token via GITHUB_TOKEN, GH_TOKEN, or `gh auth token`.

  python3 scripts/discover-skills.py --min-stars 20 --since-days 14 \
      --out .context/candidates.json \
      --eval-queue-out .context/eval-queue.json \
      --summary-out .context/discovery-summary.md
"""

import argparse
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SEED = ROOT / "web" / "data" / "sources.seed.json"
REGISTRY_INGESTED = ROOT / "registry" / "data" / "ingested.json"
REGISTRY_DISCOVERED = ROOT / "registry" / "data" / "discovered.json"
SUITES_FILE = ROOT / "registry" / "api" / "suites.json"

# Search terms that surface skill repos. GitHub caps each query's result set,
# so several overlapping phrasings beat one broad query.
QUERIES = [
    "agent skills",
    "claude skills",
    "claude code skill",
    "SKILL.md",
    "agent skill",
    "claude-code skills",
    "codex skills",
    "ai agent skills",
]

# Fetch-and-execute patterns. A hit doesn't prove malice, but a skill that
# pipes the network into a shell needs eyes on it before we list it.
DANGER_PATTERNS = [
    (r"curl[^\n|]*\|\s*(sudo\s+)?(ba)?sh", "curl|sh"),
    (r"wget[^\n|]*\|\s*(sudo\s+)?(ba)?sh", "wget|sh"),
    (r"eval\s+\"?\$\(\s*curl", "eval $(curl)"),
    (r"base64\s+-d[^\n]*\|\s*(ba)?sh", "base64|sh"),
    # Root itself, not any absolute path: deleting a specific system directory
    # is ordinary cleanup.
    (r"\bsudo\s+rm\s+-rf\s+/(\s|\*|$)", "sudo rm -rf /"),
    # Reading the private half into something that could ship it elsewhere.
    # `scp -i` / `ssh -i` pass the key to the client for auth, which is normal.
    (r"(cat|curl|echo|base64|upload|xxd)[^\n]{0,40}"
     r"~/\.ssh/id_[a-z0-9_]+(?!\.pub)", "reads ssh private key"),
    (r"\bANTHROPIC_API_KEY\b", "touches ANTHROPIC_API_KEY"),
]

# Keyword -> catalog category. First match wins, and matching is on whole words
# so "database" stops counting as a hit for "data". Order runs most specific to
# most generic: "agent" would otherwise swallow nearly everything into "ai".
CATEGORY_RULES = [
    ("testing", ["test", "tests", "testing", "playwright", "e2e", "pytest", "jest", "qa", "tdd"]),
    ("security", ["security", "secure", "vulnerability", "vulnerabilities", "pentest",
                  "owasp", "threat", "auth", "authentication", "encryption", "cve"]),
    ("devops", ["deploy", "deployment", "docker", "kubernetes", "k8s", "terraform",
                "ci", "cd", "infrastructure", "aws", "devops", "pipeline"]),
    ("styling", ["design", "css", "tailwind", "animation", "motion", "figma",
                 "theme", "styling", "ux", "typography"]),
    ("frontend", ["react", "vue", "svelte", "nextjs", "frontend", "component",
                  "ui", "browser", "dom", "remotion", "video"]),
    ("backend", ["backend", "server", "django", "rails", "microservice", "grpc",
                 "database", "sql", "postgres", "redis", "api", "endpoint"]),
    ("data", ["data", "analytics", "etl", "pandas", "dataset", "scrape",
              "scraping", "dataframe", "visualization"]),
    ("document", ["writing", "write", "docs", "documentation", "pdf", "markdown",
                  "slides", "report", "blog", "article", "content", "copy"]),
    ("ai", ["llm", "prompt", "rag", "mcp", "openai", "gpt", "claude", "agent",
            "agents", "model", "embedding", "inference"]),
    ("meta", ["skill", "skills", "workflow", "plan", "planning", "review",
              "commit", "git", "refactor", "debug", "productivity"]),
]
CATEGORY_MATCHERS = [
    (cat, re.compile(r"\b(?:%s)\b" % "|".join(re.escape(w) for w in words)))
    for cat, words in CATEGORY_RULES
]

# Heuristic suite matching for automated evaluation queuing.
SUITE_MATCH_RULES = {
    "debug-basics": ["debug", "debugging", "bug", "test", "testing", "pytest", "unittest", "tdd"],
    "spec-parse": ["spec", "parser", "parse", "edge case", "tdd", "validation", "contract"],
    "design-shotgun-landing-page": ["landing page", "landing-page", "marketing", "copy", "hero", "design"],
    "programmatic-seo-integration-directory": ["seo", "programmatic", "directory", "integration"],
    "apple-design-interactive-sheet": ["swift", "ios", "apple", "sheet", "gesture", "animation", "spring"],
    "frontend-design-signal-dashboard": ["dashboard", "frontend", "react", "css", "tailwind", "ui"],
    "marketing-ideas-constrained-launch": ["launch", "growth", "marketing", "distribution", "gtm"],
}

INVALID_LICENSES = {"", "none", "noassertion", "other"}

# Curated "awesome" lists mostly re-host other people's SKILL.md files. Listing
# them would credit the wrong author and duplicate skills we already carry, so
# they're held back unless explicitly requested.
COLLECTION_HINTS = ("awesome", "curated", "skills-collection", "skill-collection")

# A SKILL.md under one of these is test data, not a publishable skill. Security
# scanners in particular ship deliberately malicious fixtures to test against.
EXCLUDED_PATH_PARTS = re.compile(
    r"(^|/)(tests?|__tests__|testdata|fixtures?|__fixtures__|spec|specs|"
    r"node_modules|vendor|\.git|dist|build)(/|$)", re.I)

# Some CI/agent sessions run with a GitHub token scoped only to this repo;
# `api.github.com/repos/{other}/git/trees` then 403s. Code search isn't
# repo-scoped the same way, so it serves as a paced fallback.
_CODE_SEARCH_LOCK = threading.Lock()
_CODE_SEARCH_LAST = [0.0]
_CODE_SEARCH_MIN_INTERVAL = 2.5
_FAILURES_LOCK = threading.Lock()
INSPECT_FAILURES = []


def token():
    for var in ("GITHUB_TOKEN", "GH_TOKEN"):
        if os.environ.get(var):
            return os.environ[var]
    out = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True)
    if out.returncode == 0 and out.stdout.strip():
        return out.stdout.strip()
    sys.exit("no GitHub token: set GITHUB_TOKEN or run `gh auth login`")


TOKEN = None


def fetch(url, accept="application/vnd.github+json"):
    cmd = ["curl", "-sSL", "--max-time", "30",
           "-H", f"Accept: {accept}",
           "-H", f"Authorization: Bearer {TOKEN}",
           "-H", "X-GitHub-Api-Version: 2022-11-28",
           url]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=35).stdout
    except subprocess.TimeoutExpired:
        return None
    if accept == "raw":
        return out
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return None


def raw_file(repo, branch, path):
    # Unauthenticated: discovered repos are always public, and sending a
    # repo-scoped token to raw.githubusercontent.com for another repo can 404.
    cmd = ["curl", "-sSL", "--max-time", "30",
           f"https://raw.githubusercontent.com/{repo}/{branch}/{path}"]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=35)
        return res.stdout if res.returncode == 0 else ""
    except subprocess.TimeoutExpired:
        return ""


def _record_inspect_failure(repo, reason):
    with _FAILURES_LOCK:
        INSPECT_FAILURES.append({"repo": repo, "reason": reason})


def _code_search_paths(repo, max_pages=3):
    """Fallback SKILL.md discovery via paginated GitHub code search."""
    paths = []
    for page in range(1, max_pages + 1):
        with _CODE_SEARCH_LOCK:
            wait = _CODE_SEARCH_LAST[0] + _CODE_SEARCH_MIN_INTERVAL - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            url = (f"https://api.github.com/search/code?q=filename:SKILL.md+repo:{repo}"
                   f"&per_page=100&page={page}")
            data = fetch(url)
            _CODE_SEARCH_LAST[0] = time.monotonic()
        if not isinstance(data, dict) or "items" not in data:
            return paths if paths else None
        items = data["items"]
        for it in items:
            p = it.get("path", "")
            if (p == "SKILL.md" or p.endswith("/SKILL.md")) and publishable_path(p):
                paths.append(p)
        if len(items) < 100:
            break
    return sorted(set(paths))


def search_repos(query, sort, pages=3):
    """GitHub search, paginated. Returns raw repo dicts."""
    found = []
    for page in range(1, pages + 1):
        q = query.replace(" ", "+")
        url = (f"https://api.github.com/search/repositories?q={q}"
               f"&sort={sort}&order=desc&per_page=100&page={page}")
        data = fetch(url)
        if not data or "items" not in data:
            break
        found.extend(data["items"])
        if len(data["items"]) < 100:
            break
    return found


def _yaml_value(block, key):
    """Read one scalar out of a frontmatter block.

    Handles plain `key: value`, quoted values, YAML block scalars (`>`, `>-`,
    `|`, `|-`), and unflagged multi-line values (`key: first line\\n  next`).
    """
    m = re.search(rf"^{key}:[ \t]*(.*)$", block, re.M)
    if not m:
        return None
    head = m.group(1).strip()
    if head and head[0] in "\"'" and len(head) >= 2 and head[-1] == head[0]:
        return head[1:-1].strip() or None

    is_block_indicator = bool(head) and head[0] in "|>"
    lines = [] if (not head or is_block_indicator) else [head]
    rest = block[m.end():].lstrip("\r\n").splitlines()
    indent = None
    for line in rest:
        if not line.strip():
            if is_block_indicator or lines:
                lines.append("")
            continue
        pad = len(line) - len(line.lstrip())
        if pad == 0:
            break
        if indent is None:
            indent = pad
        if pad < indent:
            break
        lines.append(line[indent:].strip())
    if not lines:
        return None
    folded = (" ".join(ln for ln in lines if ln)).strip()
    return folded.strip("\"'") or None if (not is_block_indicator and folded[:1] in "\"'" and folded[-1:] == folded[:1]) else (folded or None)


def split_frontmatter_and_body(text):
    """Split SKILL.md into (frontmatter_block, body_text)."""
    normalized = (text or "").replace("\r\n", "\n")
    m = re.match(r"^---\s*\n(.*?)\n---[ \t]*(?:\n|$)", normalized, re.S)
    if not m:
        return None, normalized
    return m.group(1), normalized[m.end():].strip()


def parse_frontmatter(text):
    block, _ = split_frontmatter_and_body(text)
    if block is None:
        return None, None
    return _yaml_value(block, "name"), _yaml_value(block, "description")


def categorize(skill_text, repo_text=""):
    """Classify from the skill's own name/description first.

    The repo blurb is only a fallback: letting it vote first files every skill
    in a security-focused monorepo under "security", however unrelated.
    """
    for source in (skill_text, repo_text):
        low = source.lower()
        for category, matcher in CATEGORY_MATCHERS:
            if matcher.search(low):
                return category
    return "other"


def scan_risk(text):
    return [label for pattern, label in DANGER_PATTERNS if re.search(pattern, text, re.I)]


def is_collection(repo_row):
    haystack = f"{repo_row['full_name']} {repo_row.get('description') or ''}".lower()
    return any(h in haystack for h in COLLECTION_HINTS)


def valid_skill_name(name):
    """Catalog slugs are lowercase kebab-case; anything else installs badly."""
    return bool(re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", name or ""))


def publishable_path(path):
    return not EXCLUDED_PATH_PARTS.search(path)


def parse_iso_datetime(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def is_fresh(pushed_at, max_age_days, now=None):
    """Return True when pushed_at is within max_age_days (0 disables check)."""
    if not max_age_days:
        return True
    dt = parse_iso_datetime(pushed_at)
    if dt is None:
        return False
    ref = now or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (ref - dt) <= timedelta(days=max_age_days)


def has_valid_license(spdx):
    return bool(spdx and spdx.strip().lower() not in INVALID_LICENSES)


def compute_quality_score(stars, pushed_at, license_spdx, desc, body_len, risk_flags=None, now=None):
    """Deterministic 0-100 discovery quality score for gating and eval triage."""
    ref = now or datetime.now(timezone.utc)
    # Stars: up to 35 pts (log-scaled, 1k stars ~= 27 pts, 10k ~= 35 pts)
    star_pts = min(35.0, (math.log10(max(0, stars) + 1) / 4.0) * 35.0)
    # Freshness: up to 20 pts
    dt = parse_iso_datetime(pushed_at)
    if dt is None:
        fresh_pts = 0.0
    else:
        age_days = max(0.0, (ref - dt).total_seconds() / 86400.0)
        if age_days <= 14:
            fresh_pts = 20.0
        elif age_days <= 60:
            fresh_pts = 15.0
        elif age_days <= 180:
            fresh_pts = 10.0
        elif age_days <= 365:
            fresh_pts = 5.0
        else:
            fresh_pts = 0.0
    # License: 10 pts
    license_pts = 10.0 if has_valid_license(license_spdx) else 0.0
    # Description quality: up to 15 pts
    desc_len = len((desc or "").strip())
    if desc_len >= 60:
        desc_pts = 15.0
    elif desc_len >= 20:
        desc_pts = 10.0
    elif desc_len > 0:
        desc_pts = 4.0
    else:
        desc_pts = 0.0
    # Instruction body substance: up to 20 pts
    if body_len >= 600:
        body_pts = 20.0
    elif body_len >= 200:
        body_pts = 14.0
    elif body_len >= 80:
        body_pts = 8.0
    else:
        body_pts = 0.0
    # Risk flag penalty
    penalty = min(30.0, 15.0 * len(risk_flags or []))
    return int(round(max(0.0, min(100.0, star_pts + fresh_pts + license_pts + desc_pts + body_pts - penalty))))


def check_quality_gate(desc, body_len, license_spdx=None, quality_score=0,
                       min_desc_len=20, min_body_len=80, require_license=False,
                       min_quality_score=0):
    """Return list of failed gate reasons (empty list == passes gate)."""
    reasons = []
    if len((desc or "").strip()) < min_desc_len:
        reasons.append(f"description<{min_desc_len}")
    if body_len < min_body_len:
        reasons.append(f"body<{min_body_len}")
    if require_license and not has_valid_license(license_spdx):
        reasons.append("missing-license")
    if min_quality_score and quality_score < min_quality_score:
        reasons.append(f"quality<{min_quality_score}")
    return reasons


def load_known_sources(seed_path=SEED, ingested_path=REGISTRY_INGESTED,
                       discovered_path=REGISTRY_DISCOVERED, include_registry=True):
    """Load deduplication sets across seed catalog and (optionally) registry data."""
    def _read_list(path):
        p = Path(path)
        if not p.exists():
            return []
        try:
            data = json.loads(p.read_text())
            return data if isinstance(data, list) else []
        except (json.JSONDecodeError, OSError):
            return []

    seed = _read_list(seed_path)
    seed_repos = {s.get("source_repo", "").lower() for s in seed if s.get("source_repo")}
    seed_slugs = {s.get("slug", "").lower() for s in seed if s.get("slug")}
    seed_names = {
        s["slug"].split("/", 1)[1].lower()
        for s in seed
        if "/" in s.get("slug", "")
    }

    registry_repos, registry_slugs = set(), set()
    if include_registry:
        for path in (ingested_path, discovered_path):
            for row in _read_list(path):
                repo = (row.get("source_repo") or "").lower()
                slug = (row.get("slug") or "").lower()
                if repo:
                    registry_repos.add(repo)
                if slug:
                    registry_slugs.add(slug)

    return {
        "seed_count": len(seed),
        "seed_repos": seed_repos,
        "seed_slugs": seed_slugs,
        "seed_names": seed_names,
        "registry_repos": registry_repos,
        "registry_slugs": registry_slugs,
        "all_repos": seed_repos | registry_repos,
        "all_slugs": seed_slugs | registry_slugs,
    }


def load_suite_ids(suites_path=SUITES_FILE):
    p = Path(suites_path)
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text())
        return [s["id"] for s in data if isinstance(s, dict) and s.get("id")]
    except (json.JSONDecodeError, OSError):
        return []


def suggest_eval_suites(entry, available_suites=None):
    """Return matching eval suite IDs ordered by keyword hits."""
    haystack = f"{entry.get('skill_name', '')} {entry.get('description', '')} {entry.get('category', '')}".lower()
    allowed = set(available_suites) if available_suites else None
    scored = []
    for suite_id, keywords in SUITE_MATCH_RULES.items():
        if allowed is not None and suite_id not in allowed:
            continue
        hits = sum(1 for kw in keywords if re.search(r"\b" + re.escape(kw) + r"\b", haystack))
        if hits:
            scored.append((hits, suite_id))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [sid for _, sid in scored[:2]]


def build_eval_queue(entries, available_suites=None, max_items=50):
    """Build a prioritized evaluation queue of clean (unflagged) candidates."""
    queued = []
    for e in entries:
        if e.get("risk_flags"):
            continue
        slug = f"{e['owner']}/{e['skill_name']}"
        suites = suggest_eval_suites(e, available_suites)
        qscore = int(e.get("quality_score", 0))
        priority = qscore + (10 if suites else 0)
        primary_suite = suites[0] if suites else (available_suites[0] if available_suites else "debug-basics")
        queued.append({
            "slug": slug,
            "repo": e["repo"],
            "subpath": e.get("subpath", ""),
            "category": e.get("category", "other"),
            "stars": e.get("stars", 0),
            "quality_score": qscore,
            "priority_score": priority,
            "suggested_suites": suites,
            "eval_command": f"skillrank eval {slug} --suite {primary_suite} --trials 3",
            "status": "queued",
        })
    queued.sort(key=lambda x: (-x["priority_score"], -x["stars"], x["slug"]))
    return queued[:max_items]


def render_markdown_summary(report, eval_queue=None, added_summary=None):
    """Render a concise Markdown summary suitable for a rolling draft PR body."""
    lines = [
        "## Rolling Skill Discovery",
        "",
        f"Generated: `{report.get('generated_at', '')}`",
        "",
        "| Metric | Value |",
        "| --- | ---: |",
        f"| Min stars | {report.get('min_stars', 0)} |",
        f"| Since days / Max age days | {report.get('since_days', 0)} / {report.get('max_age_days', 0)} |",
        f"| Min quality score | {report.get('min_quality_score', 0)} |",
        f"| Repos searched | {report.get('repos_searched', 0)} |",
        f"| New repos inspected | {report.get('repos_new', 0)} |",
        f"| Skipped (already in registry/queue) | {report.get('skipped_existing_registry', 0)} |",
        f"| Collections skipped | {len(report.get('collections_skipped', []))} |",
        f"| Quality-gate rejected skills | {report.get('skills_rejected_quality', 0)} |",
        f"| Clean candidates found | {report.get('skills_found', 0) - report.get('skills_flagged', 0)} |",
        f"| Risk-flagged held back | {report.get('skills_flagged', 0)} |",
        f"| Eval queue entries | {len(eval_queue or [])} |",
        f"| Inspect failures | {len(report.get('inspect_failures', []))} |",
    ]
    if added_summary:
        lines.extend(["", f"**Catalog update:** {added_summary}"])

    if eval_queue:
        lines.extend([
            "",
            "### Top Eval Queue Candidates",
            "",
            "| Skill | Stars | Quality | Suggested Suites | Command |",
            "| --- | ---: | ---: | --- | --- |",
        ])
        for item in eval_queue[:15]:
            suites = ", ".join(item["suggested_suites"]) or "general"
            lines.append(
                f"| `{item['slug']}` | {item['stars']} | {item['quality_score']} | {suites} | `{item['eval_command']}` |"
            )

    flagged = [e for e in report.get("entries", []) if e.get("risk_flags")]
    if flagged:
        lines.extend(["", f"### Risk-Flagged (Held Back: {len(flagged)})", ""])
        for e in flagged[:25]:
            flags = ", ".join(e["risk_flags"])
            lines.append(f"- `{e['owner']}/{e['skill_name']}` ({e['repo']}): {flags}")
        if len(flagged) > 25:
            lines.append(f"- ...and {len(flagged) - 25} more in workflow artifacts")

    return "\n".join(lines) + "\n"


def _list_skill_paths(repo, branch):
    """List publishable, non-symlink SKILL.md paths via git tree API with fallback."""
    tree = fetch(f"https://api.github.com/repos/{repo}/git/trees/{branch}?recursive=1")
    if isinstance(tree, dict) and isinstance(tree.get("tree"), list):
        return [
            t["path"] for t in tree["tree"]
            if t.get("mode") != "120000"
            and t.get("type", "blob") == "blob"
            and (t["path"] == "SKILL.md" or t["path"].endswith("/SKILL.md"))
            and publishable_path(t["path"])
        ]
    fallback = _code_search_paths(repo)
    if fallback is not None:
        return fallback
    _record_inspect_failure(repo, "git tree and code-search fallback both failed")
    return []


def inspect(repo_row, max_skills, min_desc_len=20, min_body_len=80,
            require_license=False, min_quality_score=0):
    """Return (accepted_entries, rejected_count) for one repo."""
    repo = repo_row["full_name"]
    branch = repo_row.get("default_branch") or "main"
    paths = _list_skill_paths(repo, branch)
    if not paths:
        return [], 0

    stars = repo_row.get("stargazers_count", 0)
    license_spdx = (repo_row.get("license") or {}).get("spdx_id")
    pushed_at = repo_row.get("pushed_at")
    truncated = len(paths) > max_skills
    entries, rejected = [], 0
    for path in sorted(paths)[:max_skills]:
        text = raw_file(repo, branch, path)
        if not text:
            continue
        block, body = split_frontmatter_and_body(text)
        if block is None:
            continue
        name = _yaml_value(block, "name")
        desc = _yaml_value(block, "description")
        if not name or not desc:
            continue
        if not valid_skill_name(name):
            continue
        if len(desc) > 280:
            desc = desc[:277].rsplit(" ", 1)[0] + "..."
        subpath = "" if path == "SKILL.md" else path[: -len("/SKILL.md")]
        risk_flags = scan_risk(text)
        body_len = len(body.strip())
        qscore = compute_quality_score(
            stars=stars,
            pushed_at=pushed_at,
            license_spdx=license_spdx,
            desc=desc,
            body_len=body_len,
            risk_flags=risk_flags,
        )
        gate_failures = check_quality_gate(
            desc=desc,
            body_len=body_len,
            license_spdx=license_spdx,
            quality_score=qscore,
            min_desc_len=min_desc_len,
            min_body_len=min_body_len,
            require_license=require_license,
            min_quality_score=min_quality_score,
        )
        if gate_failures:
            rejected += 1
            continue
        entries.append({
            "repo": repo,
            "owner": repo.split("/")[0],
            "skill_name": name,
            "description": desc,
            "subpath": subpath,
            "source_url": (f"https://github.com/{repo}/tree/{branch}/{subpath}"
                           if subpath else f"https://github.com/{repo}"),
            "stars": stars,
            "license": license_spdx,
            "pushed_at": pushed_at,
            "body_len": body_len,
            "quality_score": qscore,
            "category": categorize(f"{name} {desc}", repo_row.get("description") or ""),
            "risk_flags": risk_flags,
            "skills_in_repo": len(paths),
            "repo_truncated": truncated,
        })
    return entries, rejected


def main():
    global TOKEN
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-stars", type=int, default=20)
    ap.add_argument("--since-days", type=int, default=0,
                    help="only repos pushed within N days (0 = no limit)")
    ap.add_argument("--max-age-days", type=int, default=0,
                    help="drop repos stale past N days or with missing pushed_at (0 = no limit)")
    ap.add_argument("--min-desc-len", type=int, default=20,
                    help="minimum frontmatter description length for SKILL.md quality gate")
    ap.add_argument("--min-body-len", type=int, default=80,
                    help="minimum SKILL.md instruction body length (excluding frontmatter)")
    ap.add_argument("--min-quality-score", type=int, default=0,
                    help="minimum computed 0-100 quality score (0 = disabled)")
    ap.add_argument("--require-license", action="store_true",
                    help="require a recognized SPDX license on the source repo")
    ap.add_argument("--no-dedupe-registry", action="store_true",
                    help="only dedupe against web/data/sources.seed.json, ignoring registry/data/*")
    ap.add_argument("--max-skills-per-repo", type=int, default=40)
    ap.add_argument("--max-repos", type=int, default=0, help="0 = no cap")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--allow-collections", action="store_true",
                    help="include awesome-list repos that re-host others' skills")
    ap.add_argument("--repos-file",
                    help="newline-separated owner/repo list to vet instead of "
                         "searching GitHub (e.g. repos mined from skills.sh)")
    ap.add_argument("--out", default=".context/candidates.json")
    ap.add_argument("--eval-queue-out", default="",
                    help="optional path to write ranked eval queue JSON for clean candidates")
    ap.add_argument("--eval-queue-limit", type=int, default=50)
    ap.add_argument("--summary-out", default="",
                    help="optional path to write Markdown discovery summary")
    args = ap.parse_args()

    TOKEN = token()
    INSPECT_FAILURES.clear()

    known = load_known_sources(include_registry=not args.no_dedupe_registry)
    print(
        f"catalog: {known['seed_count']} seed entries, "
        f"{len(known['seed_repos'])} seed repos, "
        f"{len(known['registry_repos'])} registry/queue repos",
        flush=True,
    )

    # --- discover ---
    pool = {}
    if args.repos_file:
        names = [ln.strip() for ln in Path(args.repos_file).read_text().splitlines()
                 if ln.strip() and "/" in ln]
        names = [n for n in names if n.lower() not in known["all_repos"]]
        print(f"vetting {len(names)} repos from {args.repos_file}", flush=True)
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            for meta in ex.map(lambda n: fetch(f"https://api.github.com/repos/{n}"), names):
                if meta and meta.get("full_name"):
                    pool[meta["full_name"].lower()] = meta
        print(f"  {len(pool)} repos resolved", flush=True)
    else:
        for query in QUERIES:
            for sort in ("stars", "updated"):
                hits = search_repos(query, sort)
                for r in hits:
                    pool[r["full_name"].lower()] = r
                print(f"  search {query!r} [{sort}]: +{len(hits)} (pool {len(pool)})", flush=True)

    effective_max_age = args.max_age_days or args.since_days
    now = datetime.now(timezone.utc)
    candidates, collections, skipped_registry = [], [], 0
    for r in pool.values():
        key = r["full_name"].lower()
        if key in known["seed_repos"]:
            continue
        if key in known["registry_repos"]:
            skipped_registry += 1
            continue
        if r.get("stargazers_count", 0) < args.min_stars:
            continue
        if r.get("archived") or r.get("fork"):
            continue
        if is_collection(r) and not args.allow_collections:
            collections.append(r["full_name"])
            continue
        if effective_max_age and not is_fresh(r.get("pushed_at"), effective_max_age, now=now):
            continue
        if args.require_license and not has_valid_license((r.get("license") or {}).get("spdx_id")):
            continue
        candidates.append(r)

    candidates.sort(key=lambda r: -r.get("stargazers_count", 0))
    if args.max_repos:
        candidates = candidates[: args.max_repos]
    print(f"\n{len(candidates)} new repos >= {args.min_stars} stars; verifying SKILL.md...", flush=True)

    # --- verify ---
    entries, rejected_quality, done = [], 0, 0
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        for got, rej in ex.map(
            lambda r: inspect(
                r,
                args.max_skills_per_repo,
                min_desc_len=args.min_desc_len,
                min_body_len=args.min_body_len,
                require_license=args.require_license,
                min_quality_score=args.min_quality_score,
            ),
            candidates,
        ):
            entries.extend(got)
            rejected_quality += rej
            done += 1
            if done % 50 == 0:
                print(f"  {done}/{len(candidates)} repos -> {len(entries)} skills", flush=True)

    # A repo can be new while an owner/name slug collides with something listed.
    entries = [e for e in entries
               if f"{e['owner']}/{e['skill_name']}".lower() not in known["all_slugs"]]

    # Same skill name under a different owner is usually a re-host, not a new
    # skill. Keep ours, and surface the rest as needing a human call.
    for e in entries:
        if e["skill_name"].lower() in known["seed_names"]:
            e["risk_flags"] = e["risk_flags"] + ["name already in catalog (possible re-host)"]

    with_skills = len({e["repo"] for e in entries})
    flagged = [e for e in entries if e["risk_flags"]]
    suites = load_suite_ids()
    eval_queue = build_eval_queue(entries, available_suites=suites, max_items=args.eval_queue_limit)

    report = {
        "generated_at": now.isoformat(),
        "min_stars": args.min_stars,
        "since_days": args.since_days,
        "max_age_days": effective_max_age,
        "min_desc_len": args.min_desc_len,
        "min_body_len": args.min_body_len,
        "min_quality_score": args.min_quality_score,
        "require_license": args.require_license,
        "repos_searched": len(pool),
        "repos_new": len(candidates),
        "skipped_existing_registry": skipped_registry,
        "collections_skipped": collections,
        "repos_with_skills": with_skills,
        "skills_found": len(entries),
        "skills_flagged": len(flagged),
        "skills_rejected_quality": rejected_quality,
        "inspect_failures": INSPECT_FAILURES,
        "entries": entries,
    }

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2) + "\n")

    if args.eval_queue_out:
        qout = Path(args.eval_queue_out)
        qout.parent.mkdir(parents=True, exist_ok=True)
        qout.write_text(json.dumps({
            "generated_at": now.isoformat(),
            "total_queued": len(eval_queue),
            "available_suites": suites,
            "items": eval_queue,
        }, indent=2) + "\n")
        print(f"wrote eval queue ({len(eval_queue)} items) -> {qout}")

    if args.summary_out:
        sout = Path(args.summary_out)
        sout.parent.mkdir(parents=True, exist_ok=True)
        sout.write_text(render_markdown_summary(report, eval_queue=eval_queue))
        print(f"wrote summary -> {sout}")

    print(f"\n{len(entries)} skills across {with_skills} repos "
          f"({len(candidates) - with_skills} repos had no usable SKILL.md, "
          f"{rejected_quality} rejected by quality gate)")
    print(f"{len(flagged)} carry risk flags; {len(INSPECT_FAILURES)} inspect failure(s)")
    if collections:
        print(f"{len(collections)} collection repos skipped (use --allow-collections)")
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
