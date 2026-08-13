"""Safety tests for the automatic PR rebase helper."""

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import github


class ConflictClassificationTests(unittest.TestCase):
    def test_whitespace_only_change_is_mechanical(self):
        self.assertEqual(github._classify_conflict(b"a\n", b"a  \n", None), "ours")

    def test_unchanged_ours_chooses_theirs(self):
        self.assertEqual(github._classify_conflict(b"base\n", b"new\n", b"base\n"), "theirs")

    def test_unchanged_theirs_chooses_ours(self):
        self.assertEqual(github._classify_conflict(b"new\n", b"base\n", b"base\n"), "ours")

    def test_logic_conflict_is_not_guessed(self):
        self.assertIsNone(github._classify_conflict(b"ours\n", b"theirs\n", b"base\n"))


class RebasePreflightTests(unittest.TestCase):
    def test_dirty_checkout_is_rejected_before_network_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            (root / "uncommitted.txt").write_text("worktree change\n", encoding="utf-8")
            with patch.object(github, "REPO_ROOT", root):
                result = github.rebase_pr(42)
        self.assertIn("working tree is dirty", result["error"])


if __name__ == "__main__":
    unittest.main()
