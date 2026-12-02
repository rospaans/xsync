"""The exclude check that watch mode uses, which has to agree with rsync's own patterns."""

from pathlib import Path

import pytest

from xsync import excludes as excludes_module


@pytest.mark.parametrize("path, expected", [
    ("/repo/main.py", False),
    ("/repo/src/main.py", False),
    # file patterns
    ("/repo/main.pyc", True),
    ("/repo/src/main.pyc", True),
    ("/repo/.DS_Store", True),
    # directory patterns
    ("/repo/.git/config", True),
    ("/repo/data/table.csv", True),
    # nested directories
    ("/repo/src/data/deep/table.csv", True),
    ("/repo/src/pkg/__pycache__/x.py", True),
    # internal files
    ("/repo/.xsync.files", True),
    ("/repo/.xsync.exclude", True),
    # outside the repo
    ("/elsewhere/main.py", True),
])
def test_make_excluded_checker(path, expected):
    patterns = [".git/", "data/", "__pycache__/", "*.pyc", ".DS_Store"]
    is_excluded = excludes_module.make_excluded_checker(Path("/repo"), patterns)
    assert is_excluded(path) is expected


@pytest.mark.parametrize("path, expected", [
    # "/data/" is anchored: only the top-level data folder
    ("/repo/data/table.csv", True),
    ("/repo/data/raw/deep/table.csv", True),
    ("/repo/src/pkg/data/loader.py", False),
    ("/repo/data.py", False),
    # multi-part directory pattern
    ("/repo/scripts/experiments/baseline/README.md", True),
    ("/repo/scripts/experiments/baseline/src/model.py", True),
    ("/repo/scripts/experiments/other/run.py", False),
    ("/repo/scripts/baseline.py", False),
    # anchored file pattern
    ("/repo/notes.txt", True),
    ("/repo/docs/notes.txt", False),
    # a directory pattern does not match a file of the same name
    ("/repo/src/outputs", False),
    ("/repo/src/outputs/run1.json", True),
    # an unanchored folder pattern matches that folder at any depth, as in rsync
    ("/repo/experiments/run1/checkpoints/epoch3/weights.pt", True),
    ("/repo/checkpoints/w.bin", True),
    ("/repo/experiments/checkpoints.py", False),
])
def test_excluded_checker_anchored_and_nested_patterns(path, expected):
    patterns = ["/data/", "scripts/experiments/baseline/", "/notes.txt", "outputs/", "checkpoints/"]
    is_excluded = excludes_module.make_excluded_checker(Path("/repo"), patterns)
    assert is_excluded(path) is expected


def sandbox_project(root: Path) -> Path:
    """A project as Claude Code's sandbox leaves it, next to real files with the same names."""
    root.mkdir()
    (root / ".claude" / ".cc-writes").mkdir(parents=True)                  # stand-in: only the sandbox's folder
    (root / "tests" / ".claude" / ".cc-writes").mkdir(parents=True)        # the same, where an agent ran in tests/
    (root / "tests" / "test_a.py").write_text("x")
    (root / ".bashrc").write_text("")                                      # stand-in: empty
    (root / ".vscode").mkdir()                                             # stand-in: empty folder
    (root / ".mcp.json").write_text("{}")                                  # real: has content
    (root / "sub" / ".claude" / ".cc-writes").mkdir(parents=True)
    (root / "sub" / ".claude" / "settings.json").write_text("{}")          # real: settings beside .cc-writes
    (root / "notes.txt").write_text("")                                    # empty, but not a protected name
    return root.resolve()


@pytest.mark.parametrize("rel, expected", [
    (".claude/x", True),
    (".claude/.cc-writes/staged", True),
    ("tests/.claude/x", True),
    ("tests/test_a.py", False),
    (".bashrc", True),
    (".vscode/x", True),
    (".mcp.json", False),
    ("sub/.claude/settings.json", False),
    ("sub/.claude/.cc-writes/x", True),   # .cc-writes itself is always skipped
    ("notes.txt", False),
    (".zshrc", False),                    # absent: a deletion, which is passed on
])
def test_claude_code_sandbox_leftovers_are_excluded(tmp_path, rel, expected):
    root = sandbox_project(tmp_path / "repo")
    is_excluded = excludes_module.make_excluded_checker(root, [])
    assert is_excluded(str(root / rel)) is expected


def test_rsync_patterns_name_the_stand_ins(tmp_path):
    root = sandbox_project(tmp_path / "repo")
    (root / "ignored" / ".claude" / ".cc-writes").mkdir(parents=True)  # inside an excluded folder: not searched
    (root / "odd[1]" / ".claude").mkdir(parents=True)
    patterns = ["ignored/"]
    is_excluded = excludes_module.make_excluded_checker(root, patterns)
    assert excludes_module.rsync_patterns(root, patterns, is_excluded) == [
        ".cc-writes/", "ignored/",
        "/.bashrc", "/.claude/", "/.vscode/", r"/odd\[1\]/.claude/", "/tests/.claude/",
    ]
