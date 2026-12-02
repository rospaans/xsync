"""Decide whether a path is excluded, the way rsync's exclude patterns would."""

import fnmatch
import os
import re
from pathlib import Path

from .config import INTERNAL_FILES


# Claude Code's sandbox writes into the project, in every folder an agent runs from: a
# .cc-writes folder inside .claude, and (in a Linux sandbox, such as a devcontainer) empty
# stand-ins for the files and folders it keeps agents from writing, which come and go with
# every sandboxed command. None of it belongs to the project, so it is never synced.
SANDBOX_FOLDER = ".cc-writes"
SANDBOX_PROTECTED = {
    ".bash_profile", ".bashrc", ".claude", ".gitconfig", ".gitmodules", ".idea", ".mcp.json",
    ".profile", ".ripgreprc", ".vscode", ".zprofile", ".zshrc",
}


# Excluded in every project, on top of its own exclude list
BUILT_IN_PATTERNS = [f"{SANDBOX_FOLDER}/"]


def is_sandbox_stand_in(path: Path) -> bool:
    """Whether path is an empty stand-in left by Claude Code's sandbox, rather than a real file.

    That is a file or folder with a name the sandbox protects that is empty: a file of
    0 bytes, or a folder holding nothing but the sandbox's own .cc-writes. A .claude
    folder with settings in it, or a .mcp.json with content, is real and is synced.
    """
    if path.name not in SANDBOX_PROTECTED:
        return False
    try:
        if path.is_symlink():
            return False
        if path.is_dir():
            return all(name == SANDBOX_FOLDER for name in os.listdir(path))
        return path.stat().st_size == 0
    except OSError:
        return False  # gone: a deletion, which is safe to pass on


def pattern_matches(pattern: str, parts: tuple[str, ...], is_dir: bool) -> bool:
    """Test one rsync-style exclude pattern against a path given as its components.

    Supports the common subset: a trailing / matches directories only, a leading /
    anchors at the project root, and a pattern containing / matches whole
    components at the end of the path.
    """
    if pattern.endswith("/") and not is_dir:
        return False
    anchored = pattern.startswith("/")
    pat = pattern.strip("/")
    if not pat:
        return False
    if anchored:
        return fnmatch.fnmatch("/".join(parts), pat)
    depth = pat.count("/") + 1
    return len(parts) >= depth and fnmatch.fnmatch("/".join(parts[-depth:]), pat)


def make_excluded_checker(repo_root: Path, patterns: list[str]):
    """Return a function that tests whether a resolved path should be excluded."""
    patterns = BUILT_IN_PATTERNS + list(patterns)

    def is_excluded(abs_path: str) -> bool:
        try:
            rel = Path(abs_path).relative_to(repo_root)
        except ValueError:
            return True
        if rel.name in INTERNAL_FILES:
            return True
        parts = rel.parts
        # The path itself, then every folder above it
        for depth in range(len(parts), 0, -1):
            if parts[depth - 1] in SANDBOX_PROTECTED and is_sandbox_stand_in(repo_root.joinpath(*parts[:depth])):
                return True
        for pattern in patterns:
            if pattern_matches(pattern, parts, is_dir=False):
                return True
            if any(pattern_matches(pattern, parts[:i], is_dir=True) for i in range(1, len(parts))):
                return True
        return False
    return is_excluded


def rsync_literal(rel: str) -> str:
    """A path as an rsync pattern that matches only itself: wildcard characters escaped."""
    return re.sub(r"([*?\[\]\\])", r"\\\1", rel)


def sandbox_stand_ins(repo_root: Path, is_excluded) -> list[str]:
    """The sandbox stand-ins in the project, as anchored rsync patterns (folders end in /).

    rsync cannot tell an empty .claude folder from a real one, so they are looked up
    and named one by one. Excluded folders are not searched.
    """
    found = []
    folders = [repo_root]
    while folders:
        folder = folders.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for entry in entries:
            path = Path(entry.path)
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                continue
            if is_sandbox_stand_in(path):
                found.append("/" + rsync_literal(str(path.relative_to(repo_root))) + ("/" if is_dir else ""))
            elif is_dir and not is_excluded(str(path / "x")):
                folders.append(path)
    return sorted(found)


def rsync_patterns(repo_root: Path, patterns: list[str], is_excluded) -> list[str]:
    """Everything rsync should skip: the built-in patterns, the project's own, and the sandbox stand-ins now present."""
    return BUILT_IN_PATTERNS + list(patterns) + sandbox_stand_ins(repo_root, is_excluded)
