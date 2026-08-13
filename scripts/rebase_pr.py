#!/usr/bin/env python3
"""Safely rebase one PR branch and report conflicts for the merge agent."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import github  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pr", type=int, help="open pull request number")
    parser.add_argument("--repo", type=Path, help="repository checkout (defaults to the current directory)")
    args = parser.parse_args()
    if args.repo:
        github.set_repo_context(args.repo)
    result = github.rebase_pr(args.pr)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("rebased") else 1


if __name__ == "__main__":
    raise SystemExit(main())
