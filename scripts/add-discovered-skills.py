#!/usr/bin/env python3
"""Merge vetted discover-skills.py output into web/data/sources.seed.json.

Risk-flagged entries are held back by default — they need a human read before
they go in the catalog. Run web/data/build-catalog.mjs afterwards to rebuild.

  python3 scripts/discover-skills.py --min-stars 20
  python3 scripts/add-discovered-skills.py --dry-run
  python3 scripts/add-discovered-skills.py --min-stars 250 --min-quality-score 35
"""

import argparse
import importlib.util
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SEED = ROOT / "web" / "data" / "sources.seed.json"
REGISTRY_INGESTED = ROOT / "registry" / "data" / "ingested.json"

# Reuse the discovery script's classifier so categories can be recomputed from
# a saved report without re-crawling GitHub.
_spec = importlib.util.spec_from_file_location(
    "discover_skills", Path(__file__).resolve().parent / "discover-skills.py")
_discover = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_discover)

STOPWORDS = {"the", "a", "an", "and", "or", "for", "with", "to", "of", "in", "on"}


def display_name(slug):
    return " ".join(w.capitalize() for w in re.split(r"[-_.]", slug) if w)


def tags_for(entry):
    """Three keyword-ish tags off the description, for catalog filtering."""
    words = re.findall(r"[a-z][a-z0-9+#.]{2,}", entry["description"].lower())
    seen, out = set(), []
    for w in words:
        w = w.strip(".")
        if w in STOPWORDS or w in seen or len(w) < 3:
            continue
        seen.add(w)
        out.append(w)
        if len(out) == 3:
            break
    return out or [entry["category"]]


def merge_candidates(entries, seed, min_stars=20, max_per_repo=25,
                     min_quality_score=0, include_flagged=False,
                     extra_known_slugs=None):
    """Select new vetted seed entries from discovery candidates."""
    known_slugs = {s["slug"].lower() for s in seed if s.get("slug")}
    if extra_known_slugs:
        known_slugs |= {s.lower() for s in extra_known_slugs}
    known_pairs = {
        (s["source_repo"].lower(), (s.get("subpath") or "").lower())
        for s in seed if s.get("source_repo")
    }

    added, per_repo = [], {}
    skipped_flagged, skipped_quality = 0, 0
    for e in sorted(entries, key=lambda x: (-x.get("quality_score", 0), -x.get("stars", 0))):
        if e.get("stars", 0) < min_stars:
            continue
        if min_quality_score and e.get("quality_score", 0) < min_quality_score:
            skipped_quality += 1
            continue
        if e.get("risk_flags") and not include_flagged:
            skipped_flagged += 1
            continue
        slug = f"{e['owner']}/{e['skill_name']}"
        pair = (e["repo"].lower(), (e.get("subpath") or "").lower())
        if slug.lower() in known_slugs or pair in known_pairs:
            continue
        if per_repo.get(e["repo"], 0) >= max_per_repo:
            continue

        known_slugs.add(slug.lower())
        known_pairs.add(pair)
        per_repo[e["repo"]] = per_repo.get(e["repo"], 0) + 1
        category = _discover.categorize(f"{e['skill_name']} {e['description']}")
        added.append({
            "slug": slug,
            "name": display_name(e["skill_name"]),
            "source_repo": e["repo"],
            "source_url": e["source_url"],
            "subpath": e.get("subpath", ""),
            "category": category,
            "tags": tags_for(e),
            "description": e["description"],
            "stars": e["stars"],
            "tier": "community",
        })
    return added, per_repo, skipped_flagged, skipped_quality


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--candidates", default=".context/candidates.json")
    ap.add_argument("--min-stars", type=int, default=20)
    ap.add_argument("--min-quality-score", type=int, default=0)
    ap.add_argument("--max-per-repo", type=int, default=25)
    ap.add_argument("--no-dedupe-registry", action="store_true",
                    help="do not dedupe against registry/data/ingested.json slugs")
    ap.add_argument("--include-flagged", action="store_true",
                    help="also add entries carrying risk flags (review first)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    report = json.loads(Path(args.candidates).read_text())
    seed = json.loads(SEED.read_text())
    extra_slugs = set()
    if not args.no_dedupe_registry and REGISTRY_INGESTED.exists():
        known = _discover.load_known_sources(
            seed_path=SEED,
            ingested_path=REGISTRY_INGESTED,
            discovered_path=ROOT / "registry" / "data" / "nonexistent.json",
            include_registry=True,
        )
        extra_slugs = known["registry_slugs"]

    added, per_repo, skipped_flagged, skipped_quality = merge_candidates(
        report["entries"],
        seed,
        min_stars=args.min_stars,
        max_per_repo=args.max_per_repo,
        min_quality_score=args.min_quality_score,
        include_flagged=args.include_flagged,
        extra_known_slugs=extra_slugs,
    )

    print(f"{len(added)} new entries from {len(per_repo)} repos"
          f" ({skipped_flagged} risk-flagged held back, {skipped_quality} below quality floor)")
    for a in added[:15]:
        print(f"  ★{a['stars']:>6} {a['slug']:48} [{a['category']}]")
    if len(added) > 15:
        print(f"  ... and {len(added) - 15} more")

    if args.dry_run:
        print("\ndry run — nothing written")
        return
    if not added:
        print("nothing to add")
        return

    SEED.write_text(json.dumps(added + seed, indent=2) + "\n")
    print(f"\nseed now {len(added) + len(seed)} entries -> run web/data/build-catalog.mjs")


if __name__ == "__main__":
    main()
