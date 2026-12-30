#!/usr/bin/env python3
"""Changelog fragments: one file per pull request, compiled at release.

Concurrent pull requests used to each insert a bullet under the same
``## [Unreleased]`` list. Adjacent lines conflict, each conflict is another
push, and each push reruns the repository's CI. GitHub's merge button does
not honor a custom merge driver, so ``merge=union`` does not help.

A labelled pull request adds ``changelog.d/<key>-<slug>.md`` instead of
editing that list. The file names the Keep a Changelog section in its front
matter. ``compile`` folds every fragment into one ``## [X.Y.Z] - YYYY-MM-DD``
section and deletes the fragments. Notes already under ``[Unreleased]`` are
carried into that section ahead of the fragment groups, and ``[Unreleased]``
is left empty. The shared release workflow keeps reading the versioned
heading, so the notes it publishes stay the section it already extracts.

``check`` is the pull-request gate:

* always — fragment syntax, and the structural rules that used to live in
  each repository's changelog script (one ``[Unreleased]``, a release heading
  after it, known and ordered ``###`` headings, no released heading deleted);
* with ``--require-entry`` — a changelog-labelled pull request added exactly
  one new fragment and did not touch ``CHANGELOG.md``, or it is the release
  compile (the version heading appeared and the fragments were deleted).

``check --base`` names the committed revisions used by the entry and lossless
checks. ``--head`` defaults to ``HEAD``. The lossless archive read is
``git show <head>:CHANGELOG.md``. Structure checks and the deleted-heading
comparison still read the worktree changelog. A dirty worktree is not, by
itself, a failure. Qualify the committed head before treating a local entry
check as publication evidence.

Stdlib only. The workflow fetches this file from Wilkes-Liberty/shared-ci;
callers do not vendor it.

Exit 0 when clean, 1 when a finding is printed, 2 on a usage error.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path, PurePosixPath

# Keep a Changelog 1.1.0 order. Callers append their own headings after these
# with --extra-sections; they do not get to reorder the six.
SECTIONS = (
    "Added",
    "Changed",
    "Deprecated",
    "Removed",
    "Fixed",
    "Security",
)

UNRELEASED = "## [Unreleased]"
CALENDAR_HEADING = re.compile(r"^## \[(\d{4}-\d{2}-\d{2})\]$")
SEMVER = re.compile(r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)(?:-[0-9A-Za-z]+(?:[.-][0-9A-Za-z]+)*)?")


def unreleased_heading(style: str) -> str:
    return "## Unreleased" if style == "rolling" else UNRELEASED

VERSION_HEADING = re.compile(r"^## \[(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)\]")
DATED_VERSION_HEADING = re.compile(
    r"^## \[\d+\.\d+\.\d+\] - \d{4}-\d{2}-\d{2}$"
)
LEGACY_HEADING = re.compile(r"^## v\d+\.\d+\.\d+")
FRAGMENT_NAME = re.compile(
    r"^(?=.*-)[A-Za-z0-9][A-Za-z0-9._-]*[A-Za-z0-9]\.md$"
)
CONFLICT_MARKER = re.compile(r"^(?:<{7,}|={7,}|>{7,}|\|{7,})(?:[ \t].*)?$", re.M)
H3 = re.compile(r"^### (.+?)\s*$", re.M)
HEADING_LINE = re.compile(r"^#{2,3} ", re.M)
EXTRA_NAME = re.compile(r"^[A-Z][A-Za-z0-9]*$")
# YAML mapping keys only, used to tell a second front-matter block from
# a thematic break that happens to sit next to prose containing a colon.
FRONT_MATTER_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def escape(text: str) -> str:
    """Percent-encode annotation text.

    GitHub Actions decodes ``%0A`` inside ``::error::`` into a real newline,
    which ends the annotation. Fragment text is pull-request input.
    """
    return (
        text.replace("%", "%25")
        .replace("\r", "%0D")
        .replace("\n", "%0A")
    )


def emit(errors: list[str], ok: str) -> int:
    if not errors:
        print(ok)
        return 0
    for error in errors:
        print(f"::error::{escape(error)}")
    return 1


def section_order(extra: list[str]) -> list[str]:
    order = list(SECTIONS)
    for name in extra:
        if name in order:
            raise ValueError(
                f"{name} is already a Keep a Changelog section; "
                "do not repeat it in --extra-sections"
            )
        if not EXTRA_NAME.fullmatch(name):
            raise ValueError(
                f"extra section {name!r} must look like 'Docs' "
                "(one capital letter, then letters or digits)"
            )
        order.append(name)
    return order


def parse_extra(raw: str) -> list[str]:
    return [part.strip() for part in raw.split(",") if part.strip()]


def git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
    )


def rev_parse(cwd: Path, rev: str) -> str | None:
    result = git(["rev-parse", "--verify", f"{rev}^{{commit}}"], cwd)
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def commit_parents(cwd: Path, rev: str) -> list[str]:
    result = git(["rev-list", "--parents", "-n", "1", rev], cwd)
    if result.returncode != 0:
        return []
    parts = result.stdout.split()
    return parts[1:]


def comparison_base(
    cwd: Path, base: str, head: str, pr_head: str | None
) -> str:
    """Prefer the first parent of a verified GitHub merge commit.

    A pull_request event can keep an older base SHA after GitHub regenerates
    ``refs/pull/N/merge`` against a newer target. Diffing that merge tree
    against the stale event base counts files from unrelated already-merged
    work. When ``head`` is that two-parent merge and the second parent is
    this pull request's tip, the first parent is the target actually merged
    into. A merge of the target *into* the pull request is not that shape:
    its second parent is the target, not the PR tip, so ``--base`` stands.
    """
    if not pr_head:
        return base
    resolved_head = rev_parse(cwd, head)
    resolved_pr = rev_parse(cwd, pr_head)
    if resolved_head is None or resolved_pr is None:
        return base
    parents = commit_parents(cwd, resolved_head)
    if len(parents) != 2 or parents[1] != resolved_pr:
        return base
    return parents[0]


def read_text(path: Path) -> str:
    return path.read_bytes().decode("utf-8")


def fragment_filename_error(name: str) -> str | None:
    if name.startswith("."):
        return None
    if not FRAGMENT_NAME.fullmatch(name):
        return (
            f"changelog fragment {name} must be named "
            "<key>-<slug>.md (letters, digits, '.', '_' or '-'; "
            "at least one hyphen; no directories)"
        )
    return None


def parse_fragment(path: Path, allowed: list[str]) -> tuple[str, str] | str:
    """Return ``(section, body)`` or an error string."""
    try:
        text = read_text(path)
    except UnicodeDecodeError:
        return f"{path.name} is not UTF-8"
    return parse_fragment_text(text, path.name, allowed)


def parse_fragment_text(text: str, name: str, allowed: list[str]) -> tuple[str, str] | str:
    if CONFLICT_MARKER.search(text):
        return f"{name} contains an unresolved conflict marker"
    if not text.startswith("---\n") and not text.startswith("---\r\n"):
        return f"{name} must open with a '---' front matter block"
    lines = text.splitlines()
    close_at = None
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            close_at = index
            break
    if close_at is None:
        return f"{name} front matter is not closed with '---'"
    raw = "\n".join(lines[1:close_at])
    body = "\n".join(lines[close_at + 1 :])
    fields: dict[str, str] = {}
    for line in raw.splitlines():
        if not line.strip():
            continue
        if ":" not in line:
            return f"{name} front matter line {line!r} is not 'key: value'"
        key, value = line.split(":", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            return f"{name} has an empty front matter key"
        if key in fields:
            return f"{name} repeats front matter key {key}"
        fields[key] = value
    unknown = sorted(set(fields) - {"section"})
    if unknown:
        return (
            f"{name} front matter has unknown "
            f"key{'s' if len(unknown) != 1 else ''} {', '.join(unknown)}; "
            "only 'section' is read"
        )
    section = fields.get("section", "")
    if section not in allowed:
        listed = ", ".join(allowed)
        return (
            f"{name} section {section!r} is not one of: {listed}"
        )
    if not body.strip():
        return f"{name} has an empty body"
    if HEADING_LINE.search(body):
        return (
            f"{name} body contains a markdown heading; "
            "the compile step writes the headings"
        )
    extra = extra_front_matter_error(lines, name, close_at + 1)
    if extra is not None:
        return extra
    return section, body.strip("\n")


def _fence_marker(line: str) -> str | None:
    match = FENCE_OPEN.match(line)
    if match is None:
        return None
    return match.group(1)


def _closes_fence(line: str, fence: str) -> bool:
    char = fence[0]
    match = re.match(rf"^ {{0,3}}({re.escape(char)}{{{len(fence)},}})\s*$", line)
    return match is not None


def _is_front_matter_field(line: str) -> bool:
    if ":" not in line:
        return False
    key, _value = line.split(":", 1)
    key = key.strip()
    return bool(key) and FRONT_MATTER_KEY.fullmatch(key) is not None


def extra_front_matter_error(
    lines: list[str], name: str, body_start: int
) -> str | None:
    """Reject a second YAML front-matter block in the fragment body.

    ``compile`` takes every line after the first closing ``---`` as note
    text, so a pasted second ``---`` / ``key: value`` / ``---`` block
    lands in the published changelog as literal fences. That is the
    shape this scan rejects, naming the file and the opening line.

    A markdown thematic break (a lone ``---``, or ``---`` around prose
    that is not YAML ``key: value``) is not a second block. A fenced
    `` ``` `` / ``~~~`` sample that quotes front matter is skipped, so
    a fragment may document the format. Keys must look like YAML
    identifiers (``section``, not ``See also``) so a colon in ordinary
    prose between two horizontal rules is not a false match.
    """
    fence: str | None = None
    index = body_start
    while index < len(lines):
        line = lines[index]
        if fence is None:
            marker = _fence_marker(line)
            if marker is not None:
                fence = marker
                index += 1
                continue
            if line.strip() == "---":
                keys = 0
                look = index + 1
                while look < len(lines):
                    inner = lines[look]
                    if _fence_marker(inner) is not None:
                        break
                    if inner.strip() == "---":
                        if keys >= 1:
                            return (
                                f"{name} body contains a second front matter "
                                f"block starting at line {index + 1}; "
                                "put each note in its own fragment"
                            )
                        break
                    if not inner.strip():
                        look += 1
                        continue
                    if _is_front_matter_field(inner):
                        keys += 1
                        look += 1
                        continue
                    break
        else:
            if _closes_fence(line, fence):
                fence = None
        index += 1
    return None


def render_bullet(body: str) -> str:
    """One fragment body becomes one or more markdown list items.

    Authors may write the prose bare (a dash is added) or start with ``- ``.
    Continuation lines are indented so they stay inside the item. A later
    line that already starts with ``- `` is a further item in the same entry.
    """
    lines = body.split("\n")
    out: list[str] = []
    first = True
    for line in lines:
        if first:
            out.append(line if line.startswith("- ") else "- " + line)
            first = False
            continue
        if line.strip() == "":
            out.append("")
        elif line.startswith(("  ", "\t", "- ")):
            out.append(line)
        else:
            out.append("  " + line)
    return "\n".join(out)


def load_fragments(
    directory: Path, allowed: list[str]
) -> tuple[list[tuple[str, str, str]], list[str]]:
    """Return ``(filename, section, body)`` sorted by filename, plus errors."""
    errors: list[str] = []
    found: list[tuple[str, str, str]] = []
    if directory.is_symlink():
        return found, [f"{directory} must not be a symlink"]
    if not directory.exists():
        return found, errors
    if not directory.is_dir():
        return found, [f"{directory} is not a directory"]
    for path in sorted(directory.iterdir(), key=lambda item: item.name):
        if path.is_symlink():
            errors.append(f"{path.name} must not be a symlink")
            continue
        if path.name.startswith("."):
            continue
        if not path.is_file():
            errors.append(
                f"{directory.name}/{path.name} is a directory; "
                "fragments are files, one per pull request"
            )
            continue
        name_error = fragment_filename_error(path.name)
        if name_error:
            errors.append(name_error)
            continue
        parsed = parse_fragment(path, allowed)
        if isinstance(parsed, str):
            errors.append(parsed)
            continue
        section, body = parsed
        found.append((path.name, section, body))
    return found, errors


def release_heading_lines(text: str) -> list[str]:
    lines = []
    for line in text.splitlines():
        stripped = line.rstrip()
        if stripped == UNRELEASED:
            continue
        if VERSION_HEADING.match(stripped) or LEGACY_HEADING.match(stripped) or CALENDAR_HEADING.match(stripped):
            lines.append(stripped)
    return lines


def h2_sections(text: str) -> list[tuple[str, str]]:
    """Return ``(heading line, body)`` for every ``## `` section."""
    sections: list[tuple[str, str]] = []
    current: str | None = None
    body: list[str] = []
    for line in text.splitlines():
        if line.startswith("## "):
            if current is not None:
                sections.append((current, "\n".join(body)))
            current = line.rstrip()
            body = []
        elif current is not None:
            body.append(line)
    if current is not None:
        sections.append((current, "\n".join(body)))
    return sections


def heading_order_errors(title: str, body: str, allowed: list[str]) -> list[str]:
    errors: list[str] = []
    seen: set[str] = set()
    previous = -1
    previous_name = ""
    for match in H3.finditer(body):
        name = match.group(1).strip()
        if name not in allowed:
            listed = ", ".join(allowed)
            errors.append(
                f"unknown heading '### {name}' under {title} — "
                f"expected one of: {listed}"
            )
            continue
        if name in seen:
            errors.append(
                f"duplicate '### {name}' under {title} — "
                "merge both blocks into one"
            )
        rank = allowed.index(name)
        if previous >= 0 and rank < previous:
            errors.append(
                f"'### {name}' must come before '### {previous_name}' "
                f"under {title} (order: {', '.join(allowed)})"
            )
        previous = rank
        previous_name = name
        seen.add(name)
    return errors


def structure_errors(text: str, allowed: list[str], style: str = "versioned",
                     allow_initial: bool = False, preserve_history: bool = False) -> list[str]:
    pending = unreleased_heading(style)
    errors: list[str] = []
    if CONFLICT_MARKER.search(text):
        errors.append("changelog contains an unresolved conflict marker")
    unreleased = [
        line for line in text.splitlines() if line.rstrip() == pending
    ]
    if len(unreleased) != 1:
        errors.append(
            f"expected exactly one '{pending}' heading, found {len(unreleased)}"
        )
        return errors

    sections = h2_sections(text)
    seen_unreleased = False
    followed = False
    for title, body in sections:
        if title == pending:
            seen_unreleased = True
            errors.extend(heading_order_errors(title, body, allowed))
            continue
        if seen_unreleased and not followed and VERSION_HEADING.match(title):
            followed = True
        if style == "versioned" and not preserve_history and title.startswith("## "):
            errors.extend(heading_order_errors(title, body, allowed))
    if not followed and style == "versioned" and not allow_initial:
        errors.append(
            "no '## [x.y.z]' release heading follows [Unreleased] — "
            "a release heading was probably deleted"
        )
    return errors


def deleted_heading_errors(base_text: str, head_text: str, base_name: str) -> list[str]:
    base = Counter(release_heading_lines(base_text))
    head = Counter(release_heading_lines(head_text))
    errors = []
    for heading, count in base.items():
        missing = count - head[heading]
        if missing > 0:
            errors.append(
                f"release heading '{heading}' exists on {base_name} "
                f"but not here ({missing} deleted) — a shipped release was dropped"
            )
    return errors


def parse_name_status(blob: str) -> list[tuple[str, str, str | None]]:
    """Parse ``git diff --name-status -z`` records.

    Rename and copy records carry two paths. A trailing empty field from the
    final NUL is dropped by ``split``.
    """
    parts = blob.split("\0")
    if parts and parts[-1] == "":
        parts.pop()
    records: list[tuple[str, str, str | None]] = []
    index = 0
    while index < len(parts):
        status = parts[index]
        index += 1
        if not status:
            continue
        if status[0] in ("R", "C"):
            if index + 1 >= len(parts):
                raise ValueError("truncated rename record in git diff output")
            old = parts[index]
            new = parts[index + 1]
            index += 2
            records.append((status, old, new))
        else:
            if index >= len(parts):
                raise ValueError("truncated name-status record in git diff output")
            records.append((status, parts[index], None))
            index += 1
    return records


def compilable_fragment_name(name: str) -> bool:
    """True when ``load_fragments`` would fold this filename into a release.

    Hidden names are skipped, and any other name that is not
    ``<key>-<slug>.md`` is a structure error rather than an entry. The
    labelled-PR rule has to use that same set. Counting a hidden file as
    the one required fragment lets the pull request pass with nothing the
    compiler keeps, and counting a hidden deletion as a consumed fragment
    lets a release heading pass while real entries stay uncompiled.
    """
    if not name or name.startswith(".") or "/" in name:
        return False
    return fragment_filename_error(name) is None


def is_fragment_path(path: str, fragments: str) -> bool:
    prefix = fragments.strip("/") + "/"
    if not path.startswith(prefix):
        return False
    return compilable_fragment_name(path[len(prefix) :])


def entry_errors(
    cwd: Path,
    base: str,
    head: str,
    changelog: str,
    fragments: str,
    allowed: list[str] | None = None,
    style: str = "versioned",
    required: bool = True,
    allow_initial: bool = False,
    preserve_history: bool = False,
    correction: bool = False,
    inherited_from: str | None = None,
) -> list[str]:
    if correction:
        return []
    diff = git(
        ["diff", "--name-status", "--find-renames", "-z", f"{base}...{head}"],
        cwd,
    )
    if diff.returncode != 0:
        detail = (diff.stderr or diff.stdout or "git diff failed").strip()
        return [f"could not read the pull request diff ({detail})"]
    try:
        records = parse_name_status(diff.stdout)
    except ValueError as exc:
        return [str(exc)]

    added: list[str] = []
    deleted: list[str] = []
    other: list[str] = []
    changelog_changed = False
    for status, path, extra in records:
        paths = [path] if extra is None else [path, extra]
        if changelog in paths:
            changelog_changed = True
        kind = status[0]
        if kind == "A" and is_fragment_path(path, fragments):
            added.append(path)
        elif kind == "D" and is_fragment_path(path, fragments):
            deleted.append(path)
        elif kind in ("R", "C"):
            if any(is_fragment_path(item, fragments) for item in paths):
                other.append(f"{status} {path} -> {extra}")
        elif is_fragment_path(path, fragments):
            other.append(f"{status} {path}")

    # Only the entry count changes. Imported files still pass the ordinary
    # fragment, diff and history checks; imported notes must stay intact.
    novel = added
    if inherited_from:
        imported = git(["diff", "--name-only", "--diff-filter=A", "-z",
                        f"{base}...{inherited_from}", "--", fragments], cwd)
        if imported.returncode:
            return ["could not read inherited fragment changes"]
        for path in imported.stdout.split("\0"):
            if (is_fragment_path(path, fragments)
                    and show_file(cwd, inherited_from, path) != show_file(cwd, head, path)):
                return ["imported default-branch fragments must remain unchanged"]
        novel = [path for path in added
                 if show_file(cwd, inherited_from, path) is None
                 or show_file(cwd, inherited_from, path) != show_file(cwd, head, path)]
    fragment_only = (
        len(novel) == 1 and not deleted and not other and not changelog_changed
    )
    if fragment_only or (not required and not added and not deleted and not other and not changelog_changed):
        return []

    if changelog_changed and not added and not other:
        # Reproduce compilation from the merge base. A heading and deleted
        # files alone do not prove their contents survived in the release.
        merged = git(["merge-base", base, head], cwd)
        if merged.returncode:
            return ["could not find the merge base for compile verification"]
        revision = merged.stdout.strip()
        previous = show_file(cwd, revision, changelog)
        current = show_file(cwd, head, changelog)
        if previous is None or current is None:
            return ["could not read changelog snapshots for compile verification"]
        names = git(["ls-tree", "-r", "--name-only", revision, "--", fragments], cwd)
        expected_paths = [name for name in names.stdout.splitlines()
                          if is_fragment_path(name, fragments)]
        if names.returncode or set(expected_paths) != set(deleted):
            return ["release compile must consume every pending fragment"]
        entries = []
        for path in sorted(expected_paths):
            raw = show_file(cwd, revision, path)
            if raw is None:
                return ["could not read a consumed fragment"]
            parsed = parse_fragment_text(raw, Path(path).name, allowed or list(SECTIONS))
            if isinstance(parsed, str):
                return [parsed]
            entries.append((Path(path).name, *parsed))
        old_headings = {title for title, _ in h2_sections(previous)}
        new_headings = [title for title, _ in h2_sections(current)
                        if title not in old_headings]
        if len(new_headings) != 1:
            return ["release compile must add exactly one archive heading"]
        title = new_headings[0]
        match = (re.fullmatch(r"## \[(.+)\] - (\d{4}-\d{2}-\d{2})", title)
                 if style == "versioned" else CALENDAR_HEADING.fullmatch(title))
        if match is None:
            return ["release compile has an invalid archive heading"]
        version = match[1] if style == "versioned" else None
        date = match[2] if style == "versioned" else match[1]
        try:
            expected = compile_text(previous, entries, allowed or list(SECTIONS),
                                    style, version, date, allow_initial, preserve_history)
        except ValueError as exc:
            return [f"release compile: {exc}"]
        if current == expected:
            return []
        return ["release compile differs from the lossless compiler output; notes or history changed"]

    detail = (
        f"added {len(added)} fragment(s), deleted {len(deleted)}, "
        f"other fragment changes {len(other)}, "
        f"CHANGELOG.md {'changed' if changelog_changed else 'unchanged'}"
    )
    return [
        "a pull request requiring an entry must add exactly one "
        "changelog.d/<key>-<slug>.md fragment and leave CHANGELOG.md "
        "untouched, or be the release compile (CHANGELOG.md gains a "
        "'## [X.Y.Z] - YYYY-MM-DD' heading and the consumed fragments "
        f"are deleted). Optional entries must follow the same storage rules ({detail})"
    ]


def show_file(cwd: Path, rev: str, path: str) -> str | None:
    shown = subprocess.run(["git", "show", f"{rev}:{path}"], cwd=cwd, capture_output=True)
    if shown.returncode != 0:
        return None
    return shown.stdout.decode("utf-8")


CORRECTIONS_DIR = "changelog.corrections"
CORRECTION_NAME = re.compile(r"[0-9]+-[a-z0-9][a-z0-9-]*\.json")
CORRECTION_HEADING = re.compile(
    rf"## (?:\[(?:{SEMVER.pattern}|\d{{4}}-\d{{2}}-\d{{2}})\]|v{SEMVER.pattern})"
    r"(?: - \d{4}-\d{2}-\d{2})?"
)


def correction_path(path: str) -> bool:
    """Corrections use normalized repository paths, never filesystem aliases."""
    pure = PurePosixPath(path)
    return bool(path and not pure.is_absolute() and pure.as_posix() == path
                and ".." not in pure.parts and "\\" not in path
                and not any(ord(char) < 32 for char in path))


def raw_git(cwd: Path, args: list[str]) -> bytes:
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True)
    if result.returncode:
        raise ValueError("cannot read correction comparison snapshots")
    return result.stdout


def correction_tree(cwd: Path, revision: str, paths: list[str]) -> dict[str, tuple[str, str]]:
    """Read modes and object IDs without quoting or newline normalization."""
    result = {}
    for entry in raw_git(cwd, ["ls-tree", "-rz", "--full-tree", revision, "--", *paths]).split(b"\0"):
        if not entry:
            continue
        metadata, path = entry.split(b"\t", 1)
        mode, kind, oid = metadata.decode("ascii").split()
        if kind != "blob":
            raise ValueError("correction inputs must be ordinary files")
        result[path.decode("utf-8")] = (mode, oid)
    return result


def correction_file(cwd: Path, path: str, entry: tuple[str, str]) -> bytes:
    if entry[0] not in {"100644", "100755"}:
        raise ValueError("correction inputs must not be symlinks")
    location = cwd
    for part in PurePosixPath(path).parts:
        location = location / part
        if location.is_symlink():
            raise ValueError("correction input paths must not contain symlinks")
    raw = raw_git(cwd, ["cat-file", "blob", entry[1]])
    if not location.is_file() or location.read_bytes() != raw:
        raise ValueError("correction inputs must match the checked commit")
    return raw


def no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate correction manifest field")
        result[key] = value
    return result


def correction_manifest(raw: bytes, fragments: str | None) -> dict:
    """Validate hash-only intent without including rejected values in errors."""
    if len(raw) > 65536:
        raise ValueError("correction manifest exceeds the size limit")
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=no_duplicate_keys)
    except (ValueError, UnicodeError):
        raise ValueError("invalid correction manifest JSON") from None
    fields = {"schema", "reason", "fragment", "releases"}
    if not isinstance(data, dict) or set(data) != fields:
        raise ValueError("invalid correction manifest fields")
    if type(data["schema"]) is not int or data["schema"] != 1:
        raise ValueError("unsupported correction manifest schema")
    if data["reason"] != "internal-reference-removal":
        raise ValueError("unsupported correction reason code")
    fragment = data["fragment"]
    if not isinstance(fragment, str) or not correction_path(fragment):
        raise ValueError("invalid correction fragment path")
    if (fragments is not None and not is_fragment_path(fragment, fragments)) or not re.fullmatch(r"[0-9]+-[A-Za-z0-9._-]+\.md", Path(fragment).name):
        raise ValueError("correction fragment must use a public numeric issue identifier")
    entries = data["releases"]
    if not isinstance(entries, list) or not 1 <= len(entries) <= 32:
        raise ValueError("correction must identify one to thirty-two archives")
    headings = set()
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"heading", "before_sha256", "after_sha256"}:
            raise ValueError("invalid correction archive fields")
        heading = entry["heading"]
        if not isinstance(heading, str) or CORRECTION_HEADING.fullmatch(heading) is None or heading in headings:
            raise ValueError("invalid or duplicate correction archive heading")
        headings.add(heading)
        hashes = [entry["before_sha256"], entry["after_sha256"]]
        if any(not isinstance(value, str) or re.fullmatch(r"[a-f0-9]{64}", value) is None for value in hashes):
            raise ValueError("invalid correction archive hash")
        if hashes[0] == hashes[1]:
            raise ValueError("correction archive hashes must describe a change")
    return data


def raw_sections(raw: bytes) -> list[tuple[str, int, int]]:
    """A span starts at its H2 byte and ends immediately before the next H2."""
    starts = []
    offset = 0
    for line in raw.splitlines(keepends=True):
        if line.startswith(b"## "):
            starts.append((line.rstrip(b"\r\n").decode("utf-8"), offset))
        offset += len(line)
    return [(heading, start, starts[index + 1][1] if index + 1 < len(starts) else len(raw))
            for index, (heading, start) in enumerate(starts)]


def correction_transaction(
    cwd: Path, base: str, head: str, changelog: str, fragments: str,
    allowed: list[str], style: str, enabled: bool,
) -> tuple[bool, list[str]]:
    """Recognize one explicit archive correction; normal compiles stay separate.

    An intent is an auditable exception, not proof of semantic justification.
    Existing manifests are immutable, even when the opt-in is later removed.
    """
    try:
        if not enabled:
            old_audit = correction_tree(cwd, base, [CORRECTIONS_DIR])
            new_audit = correction_tree(cwd, head, [CORRECTIONS_DIR])
            if not old_audit and not new_audit:
                return False, []
        paths = [changelog, fragments, CORRECTIONS_DIR]
        if not all(correction_path(path) for path in paths):
            raise ValueError("correction comparison requires normalized repository paths")
        old_tree = correction_tree(cwd, base, paths)
        new_tree = correction_tree(cwd, head, paths)
        prefix = CORRECTIONS_DIR + "/"
        old_manifests = {path: value for path, value in old_tree.items() if path.startswith(prefix)}
        new_manifests = {path: value for path, value in new_tree.items() if path.startswith(prefix)}
        if CORRECTIONS_DIR in old_tree or CORRECTIONS_DIR in new_tree:
            raise ValueError("correction manifests require a real directory")
        if any(new_manifests.get(path) != value for path, value in old_manifests.items()):
            raise ValueError("existing correction manifests are immutable")
        manifests = {}
        for path, entry in new_manifests.items():
            name = path[len(prefix):]
            if CORRECTION_NAME.fullmatch(name) is None:
                raise ValueError("invalid correction manifest filename")
            manifests[path] = correction_manifest(
                correction_file(cwd, path, entry), fragments if path not in old_manifests else None
            )
        added = set(new_manifests) - set(old_manifests)
        if not enabled and added:
            raise ValueError("history corrections require explicit opt-in")
        if not enabled:
            return False, []
        if changelog not in old_tree or changelog not in new_tree:
            raise ValueError("history correction needs an existing changelog")
        if old_tree[changelog][0] not in {"100644", "100755"}:
            raise ValueError("correction inputs must not be symlinks")
        previous = raw_git(cwd, ["cat-file", "blob", old_tree[changelog][1]])
        current = correction_file(cwd, changelog, new_tree[changelog])
        previous.decode("utf-8")
        current.decode("utf-8")
        old_sections = raw_sections(previous)
        new_sections = raw_sections(current)
        if not added:
            # A normal compile may add an archive, but every existing archive
            # must remain byte-identical. Pending notes retain their old policy.
            old_order = [title for title, _start, _end in old_sections
                         if title != unreleased_heading(style)]
            retained_order = [title for title, _start, _end in new_sections if title in old_order]
            if retained_order != old_order:
                raise ValueError("historical archive order must remain unchanged")
            for heading, start, end in old_sections:
                if heading == unreleased_heading(style):
                    continue
                matches = [(a, b) for title, a, b in new_sections if title == heading]
                if len(matches) != 1 or previous[start:end] != current[matches[0][0]:matches[0][1]]:
                    raise ValueError("historical changes require a new correction manifest")
            return False, []
        if len(added) != 1:
            raise ValueError("a correction transaction adds exactly one manifest")
        manifest = manifests[next(iter(added))]
        fragment = manifest["fragment"]
        fragment_prefix = fragments + "/"
        old_fragments = {path: value for path, value in old_tree.items() if path.startswith(fragment_prefix)}
        new_fragments = {path: value for path, value in new_tree.items() if path.startswith(fragment_prefix)}
        if fragment in old_fragments or fragment not in new_fragments:
            raise ValueError("a correction transaction needs one new ordinary fragment")
        if new_fragments != {**old_fragments, fragment: new_fragments[fragment]}:
            raise ValueError("correction cannot modify or consume other pending fragments")
        fragment_raw = correction_file(cwd, fragment, new_fragments[fragment])
        if isinstance(parse_fragment_text(fragment_raw.decode("utf-8"), Path(fragment).name, allowed), str):
            raise ValueError("invalid correction fragment")
        before_headers = [line for line in previous.splitlines(keepends=True) if re.match(rb"^#{1,6} ", line)]
        after_headers = [line for line in current.splitlines(keepends=True) if re.match(rb"^#{1,6} ", line)]
        if before_headers != after_headers:
            raise ValueError("correction must preserve every heading and its order")
        replacements = []
        for entry in manifest["releases"]:
            heading = entry["heading"]
            before = [(a, b) for title, a, b in old_sections if title == heading]
            after = [(a, b) for title, a, b in new_sections if title == heading]
            if len(before) != 1 or len(after) != 1:
                raise ValueError("correction archive must exist exactly once in both snapshots")
            start, end = before[0]
            replacement = current[after[0][0]:after[0][1]]
            if hashlib.sha256(previous[start:end]).hexdigest() != entry["before_sha256"] or hashlib.sha256(replacement).hexdigest() != entry["after_sha256"]:
                raise ValueError("correction archive hash does not match its snapshot")
            replacements.append((start, end, replacement))
        expected = previous
        for start, end, replacement in sorted(replacements, reverse=True):
            expected = expected[:start] + replacement + expected[end:]
        if expected != current:
            raise ValueError("correction changes unlisted history, pending content or preamble")
        return True, []
    except (ValueError, UnicodeError, OSError):
        # Never echo removed text, malformed metadata values, or Git diagnostics.
        return False, ["invalid history correction transaction; check intent, hashes, paths and unchanged history"]


PENDING_CORRECTIONS_DIR = "changelog.pending-corrections"
PENDING_ERROR = (
    "invalid pending fragment correction; check intent, hashes, paths and unchanged history"
)


def pending_manifest(raw: bytes, fragments: str) -> dict:
    """Validate a pending-note correction without echoing rejected values."""
    if len(raw) > 65536:
        raise ValueError("pending correction manifest exceeds the size limit")
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=no_duplicate_keys)
    except (ValueError, UnicodeError):
        raise ValueError("invalid pending correction manifest JSON") from None
    fields = {"schema", "reason", "fragment", "before_sha256", "after_sha256"}
    if not isinstance(data, dict) or set(data) != fields:
        raise ValueError("invalid pending correction manifest fields")
    if type(data["schema"]) is not int or data["schema"] != 1:
        raise ValueError("unsupported pending correction manifest schema")
    if data["reason"] != "pending-note-correction":
        raise ValueError("unsupported pending correction reason code")
    fragment = data["fragment"]
    if (not isinstance(fragment, str) or not correction_path(fragment)
            or not is_fragment_path(fragment, fragments)):
        raise ValueError("invalid pending correction fragment path")
    if not re.fullmatch(r"[0-9]+-[A-Za-z0-9._-]+\.md", Path(fragment).name):
        raise ValueError("pending correction fragment must use a public numeric issue identifier")
    hashes = [data["before_sha256"], data["after_sha256"]]
    if any(not isinstance(value, str) or re.fullmatch(r"[a-f0-9]{64}", value) is None
           for value in hashes):
        raise ValueError("invalid pending correction fragment hash")
    if hashes[0] == hashes[1]:
        raise ValueError("pending correction hashes must describe a change")
    return data


def _tree_files(tree: dict[str, tuple[str, str]], prefix: str) -> dict[str, tuple[str, str]]:
    root = prefix + "/"
    return {path: value for path, value in tree.items() if path.startswith(root)}


def pending_correction_transaction(
    cwd: Path, base: str, head: str, changelog: str, fragments: str,
    allowed: list[str], enabled: bool,
) -> tuple[bool, list[str]]:
    """Accept one manifested edit of an existing pending fragment.

    Released history, the changelog bytes, unrelated fragments and existing
    manifests stay put. This is not an archive correction and not a release
    compile. Diagnostics do not echo fragment text.

    With the feature off and no pending manifest in either snapshot, return
    before the transaction path rules. Callers that still pass a trailing
    slash, such as ``--fragments changelog.d/``, keep the historical check.
    """
    try:
        if not enabled:
            old_audit = correction_tree(cwd, base, [PENDING_CORRECTIONS_DIR])
            new_audit = correction_tree(cwd, head, [PENDING_CORRECTIONS_DIR])
            if not old_audit and not new_audit:
                return False, []
        paths = [changelog, fragments, PENDING_CORRECTIONS_DIR, CORRECTIONS_DIR]
        if not all(correction_path(path) for path in paths):
            raise ValueError("pending correction comparison requires normalized paths")
        old_tree = correction_tree(cwd, base, paths)
        new_tree = correction_tree(cwd, head, paths)
        prefix = PENDING_CORRECTIONS_DIR + "/"
        old_manifests = _tree_files(old_tree, PENDING_CORRECTIONS_DIR)
        new_manifests = _tree_files(new_tree, PENDING_CORRECTIONS_DIR)
        if PENDING_CORRECTIONS_DIR in old_tree or PENDING_CORRECTIONS_DIR in new_tree:
            raise ValueError("pending correction manifests require a real directory")
        if any(new_manifests.get(path) != value for path, value in old_manifests.items()):
            raise ValueError("existing pending correction manifests are immutable")
        added = set(new_manifests) - set(old_manifests)
        if not enabled:
            if added:
                raise ValueError("pending fragment corrections require explicit opt-in")
            return False, []
        if not added:
            return False, []
        if len(added) != 1:
            raise ValueError("a pending correction adds exactly one manifest")
        manifest_path = next(iter(added))
        manifest_name = manifest_path[len(prefix):]
        if CORRECTION_NAME.fullmatch(manifest_name) is None:
            raise ValueError("invalid pending correction manifest filename")
        manifest = pending_manifest(
            correction_file(cwd, manifest_path, new_manifests[manifest_path]), fragments
        )
        fragment = manifest["fragment"]
        if changelog not in old_tree or changelog not in new_tree:
            raise ValueError("pending correction needs an existing changelog")
        if old_tree[changelog][0] not in {"100644", "100755"} or new_tree[changelog] != old_tree[changelog]:
            raise ValueError("pending correction cannot change the changelog")
        if _tree_files(old_tree, CORRECTIONS_DIR) != _tree_files(new_tree, CORRECTIONS_DIR):
            raise ValueError("pending correction cannot include an archive correction")
        old_fragments = _tree_files(old_tree, fragments)
        new_fragments = _tree_files(new_tree, fragments)
        if fragment not in old_fragments or fragment not in new_fragments:
            raise ValueError("pending correction must edit one existing fragment")
        if set(old_fragments) != set(new_fragments):
            raise ValueError("pending correction cannot add or delete fragments")
        changed = [path for path in old_fragments if old_fragments[path] != new_fragments[path]]
        if changed != [fragment]:
            raise ValueError("pending correction cannot modify unrelated fragments")
        if old_fragments[fragment][0] not in {"100644", "100755"}:
            raise ValueError("pending correction inputs must not be symlinks")
        before = raw_git(cwd, ["cat-file", "blob", old_fragments[fragment][1]])
        after = correction_file(cwd, fragment, new_fragments[fragment])
        if hashlib.sha256(before).hexdigest() != manifest["before_sha256"]:
            raise ValueError("pending correction before-hash does not match the base fragment")
        if hashlib.sha256(after).hexdigest() != manifest["after_sha256"]:
            raise ValueError("pending correction after-hash does not match the head fragment")
        if isinstance(parse_fragment_text(after.decode("utf-8"), Path(fragment).name, allowed), str):
            raise ValueError("malformed pending fragment")
        return True, []
    except (ValueError, UnicodeError, OSError):
        return False, [PENDING_ERROR]


def partition_unreleased(
    body: str, allowed: list[str]
) -> tuple[str, dict[str, str]] | str:
    """Split an ``[Unreleased]`` body into a preamble and ``###`` blocks.

    Blocks keep the author's bytes. Compile appends new bullets under the
    same heading instead of rewriting the hand-written ones, and it refuses
    an unknown or duplicate heading rather than dropping notes.
    """
    if not H3.search(body):
        return body.strip("\n"), {}
    parts = re.split(r"(?m)^### ", body)
    preamble = parts[0].strip("\n")
    blocks: dict[str, str] = {}
    for part in parts[1:]:
        heading, _sep, rest = part.partition("\n")
        heading = heading.strip()
        if heading not in allowed:
            listed = ", ".join(allowed)
            return (
                f"[Unreleased] contains unknown heading '### {heading}' "
                f"— expected one of: {listed}"
            )
        if heading in blocks:
            return (
                f"[Unreleased] contains duplicate '### {heading}' — "
                "merge both blocks before compiling"
            )
        blocks[heading] = rest.strip("\n")
    return preamble, blocks


def render_release(preamble: str, existing: dict[str, str],
                   fragments: list[tuple[str, str, str]],
                   allowed: list[str]) -> str:
    grouped: dict[str, list[str]] = {name: [] for name in allowed}
    for _name, section, body in fragments:
        grouped[section].append(render_bullet(body))
    chunks: list[str] = []
    if preamble.strip():
        chunks.append(preamble.strip("\n"))
    for name in allowed:
        raw = existing.get(name, "")
        bullets = grouped[name]
        if not raw and not bullets:
            continue
        lines = [f"### {name}"]
        if raw:
            lines.append(raw)
        lines.extend(bullets)
        chunks.append("\n".join(lines))
    return "\n\n".join(chunks).rstrip() + "\n"


def splice_version(text: str, version: str | None, date: str, body: str,
                   style: str = "versioned") -> str:
    """Insert the version section after ``[Unreleased]`` and empty that section.

    The bytes from the following release heading to the end of the file are
    copied unchanged. Raises ``ValueError`` when ``[Unreleased]`` is missing
    or repeated — the structural check reports that case first, and compile
    refuses to guess which block to replace.
    """
    pending = unreleased_heading(style)
    archive = f"## [{version}] - {date}" if style == "versioned" else f"## [{date}]"
    lines = text.splitlines(keepends=True)
    start = None
    end = None
    for index, line in enumerate(lines):
        if line.rstrip("\r\n") == pending:
            if start is not None:
                raise ValueError(f"more than one '{pending}' heading")
            start = index
        elif start is not None and end is None and line.startswith("## "):
            end = index
            break
    if start is None:
        raise ValueError(f"no '{pending}' heading to compile into")
    tail = "".join(lines[end:]) if end is not None else ""
    if not body.endswith("\n"):
        body += "\n"
    # A blank line between the new section and the previous release heading.
    spacer = "\n" if tail else ""
    insertion = (
        f"{pending}\n"
        f"\n"
        f"{archive}\n"
        f"\n"
        f"{body}"
        f"{spacer}"
    )
    prefix = "".join(lines[:start])
    return prefix + insertion + tail


def compile_text(
    text: str,
    found: list[tuple[str, str, str]],
    allowed: list[str],
    style: str,
    version: str | None,
    date: str,
    allow_initial: bool = False,
    preserve_history: bool = False,
) -> str:
    if style == "versioned" and (version is None or not SEMVER.fullmatch(version)):
        raise ValueError("--version must be MAJOR.MINOR.PATCH[-suffix]")
    if style != "versioned" and version is not None:
        raise ValueError("--version is only valid for versioned changelogs")
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            raise ValueError("date shape")
        dt.date.fromisoformat(date)
    except ValueError as exc:
        raise ValueError("--date must be YYYY-MM-DD") from exc
    archive = f"## [{version}]" if style == "versioned" else f"## [{date}]"
    if any(line == archive or line.startswith(archive + " ")
           for line in text.splitlines()):
        raise ValueError(f"changelog already has a '{archive}' heading")
    errors = structure_errors(text, allowed, style, allow_initial, preserve_history)
    if errors:
        raise ValueError("; ".join(errors))
    body = next(body for title, body in h2_sections(text)
                if title == unreleased_heading(style))
    partitioned = partition_unreleased(body, allowed)
    if isinstance(partitioned, str):
        raise ValueError(partitioned)
    preamble, existing = partitioned
    rendered = render_release(preamble, existing, found, allowed)
    substantive = re.sub(r"<!--[\s\S]*?-->", "", rendered)
    if not any(line.strip() and not re.match(r"^\s*(?:#{1,6}(?:\s|$)|\[[^]]+\]:)", line)
               for line in substantive.splitlines()):
        raise ValueError("no substantive pending notes to compile")
    return splice_version(text, version, date, rendered, style)


def cmd_check(args: argparse.Namespace) -> int:
    try:
        allowed = section_order(parse_extra(args.extra_sections))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    changelog = Path(args.changelog)
    fragments = Path(args.fragments)
    if changelog.is_symlink() or not changelog.is_file():
        print(f"::error::cannot read {changelog}")
        return 1
    try:
        text = read_text(changelog)
    except UnicodeDecodeError:
        print(f"::error::{escape(str(changelog))} is not UTF-8")
        return 1

    errors = structure_errors(text, allowed, args.format, args.allow_initial_release, args.preserve_history)
    _found, fragment_errors = load_fragments(fragments, allowed)

    if args.base:
        cwd = Path.cwd()
        head = args.head or "HEAD"
        base = comparison_base(cwd, args.base, head, args.pr_head)
        if args.inherited_from:
            # The workflow supplies this SHA from the base repository API.
            # A synthetic merge can contain newer base commits that the PR
            # itself never imported, so ancestry must use the actual PR tip.
            if (not re.fullmatch(r"[0-9a-f]{40}", args.inherited_from)
                    or git(["merge-base", "--is-ancestor", args.inherited_from,
                            args.pr_head or head], cwd).returncode != 0):
                print("::error::inherited default-branch commit must be an ancestor of the PR head")
                return 1
        resolved_base = rev_parse(cwd, base)
        resolved_head = rev_parse(cwd, head)
        if resolved_base and resolved_head:
            print(
                "comparison revisions: "
                f"base {resolved_base} head {resolved_head}; "
                "entry and lossless checks read those commits. "
                "Structure and deleted-heading checks read the worktree changelog."
            )
        else:
            print(
                "comparison revisions are unresolved; entry and lossless "
                "checks use committed git objects. Structure and "
                "deleted-heading checks read the worktree changelog."
            )
        previous = show_file(cwd, base, args.changelog)
        if previous is None:
            print(
                f"note: {args.changelog} is not on {base}; "
                "skipping the deleted-release check"
            )
        else:
            errors.extend(deleted_heading_errors(previous, text, base))
        correction, correction_errors = correction_transaction(
            cwd, base, head, args.changelog, args.fragments, allowed,
            args.format, args.allow_history_corrections,
        )
        errors.extend(correction_errors)
        pending, pending_errors = pending_correction_transaction(
            cwd, base, head, args.changelog, args.fragments, allowed,
            args.allow_pending_corrections,
        )
        if pending_errors:
            # load_fragments quotes front-matter lines. A rejected pending
            # transaction, including a missing opt-in, reports only the
            # generic failure so that text stays out of the CI log.
            return emit(pending_errors, "Changelog fragments OK.")
        errors.extend(fragment_errors)
        if correction and pending:
            errors.append(PENDING_ERROR)
        if args.require_entry or args.enforce_fragments:
            errors.extend(
                entry_errors(cwd, base, head, args.changelog, args.fragments,
                             allowed, args.format, args.require_entry, args.allow_initial_release,
                             args.preserve_history, correction or pending, args.inherited_from)
            )
    else:
        errors.extend(fragment_errors)
        if args.inherited_from or args.require_entry or args.enforce_fragments or args.allow_history_corrections or args.allow_pending_corrections:
            option = "--allow-pending-corrections" if args.allow_pending_corrections else (
                "--allow-history-corrections" if args.allow_history_corrections else "--require-entry"
            )
            print(f"error: {option} needs --base", file=sys.stderr)
            return 2

    return emit(errors, "Changelog fragments OK.")


def cmd_compile(args: argparse.Namespace) -> int:
    try:
        allowed = section_order(parse_extra(args.extra_sections))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.format == "versioned" and (args.version is None or not SEMVER.fullmatch(args.version)):
        print("error: --version must be MAJOR.MINOR.PATCH[-suffix]", file=sys.stderr)
        return 2
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.date):
            raise ValueError("date shape")
        dt.date.fromisoformat(args.date)
    except ValueError:
        print("error: --date must be YYYY-MM-DD", file=sys.stderr)
        return 2

    changelog = Path(args.changelog)
    fragments = Path(args.fragments)
    if changelog.is_symlink() or not changelog.is_file():
        print(f"error: cannot read {changelog}", file=sys.stderr)
        return 2
    try:
        text = read_text(changelog)
    except UnicodeDecodeError:
        print(f"error: {changelog} is not UTF-8", file=sys.stderr)
        return 1

    archive = f"## [{args.version}]" if args.format == "versioned" else f"## [{args.date}]"
    if any(line == archive or line.startswith(archive + " ") for line in text.splitlines()):
        print(f"error: changelog already has a '{archive}' heading", file=sys.stderr)
        return 1

    found, errors = load_fragments(fragments, allowed)
    if errors:
        for error in errors:
            print(f"::error::{escape(error)}")
        return 1
    try:
        spliced = compile_text(text, found, allowed, args.format, args.version,
                               args.date, args.allow_initial_release, args.preserve_history)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.command == "render":
        print(spliced, end="")
        return 0

    # Exclusive creation prevents a pre-existing temporary symlink from being
    # followed. Keep the temporary beside the destination for atomic replace.
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="", dir=changelog.parent,
            prefix=f".{changelog.name}.", delete=False,
        ) as output:
            temporary = Path(output.name)
            output.write(spliced)
        os.chmod(temporary, changelog.stat().st_mode & 0o777)
        os.replace(temporary, changelog)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    for name, _section, _body in found:
        (fragments / name).unlink()
    print(
        f"Compiled {len(found)} fragment(s) into {args.version or args.date}."
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    check = sub.add_parser("check", help="validate fragments and CHANGELOG.md")
    check.add_argument("--changelog", default="CHANGELOG.md")
    check.add_argument("--fragments", default="changelog.d")
    check.add_argument(
        "--base",
        help="git rev whose release headings must still be present; "
             "entry and lossless checks compare this committed object",
    )
    check.add_argument("--head", default="HEAD")
    check.add_argument(
        "--pr-head",
        help="PR tip; rebind --base to the first parent when --head is that tip's merge commit",
    )
    check.add_argument(
        "--require-entry",
        action="store_true",
        help="enforce the changelog-label rule against base...head",
    )
    check.add_argument(
        "--extra-sections",
        default="",
        help="comma-separated ### headings allowed after the Keep a Changelog six",
    )
    check.add_argument("--inherited-from",
                       help="trusted default-branch ancestor SHA whose unchanged fragments are imported")
    check.add_argument("--enforce-fragments", action="store_true",
                       help="reject shared changelog edits even when no entry is required")
    check.add_argument("--format", choices=("versioned", "calendar", "rolling"), default="versioned")
    check.add_argument("--allow-initial-release", action="store_true")
    check.add_argument("--preserve-history", action="store_true",
                       help="validate pending sections without reformatting existing archives")
    check.add_argument("--allow-history-corrections", action="store_true",
                       help="accept a hash-manifested correction transaction; requires --base")
    check.add_argument("--allow-pending-corrections", action="store_true",
                       help="accept one manifested edit of an existing pending fragment; requires --base")
    check.set_defaults(func=cmd_check)

    for command in ("compile", "render"):
        compile_cmd = sub.add_parser(
            command,
            help="compile fragments into an archive; render previews without writes",
        )
        compile_cmd.add_argument("--changelog", default="CHANGELOG.md")
        compile_cmd.add_argument("--fragments", default="changelog.d")
        compile_cmd.add_argument("--version")
        compile_cmd.add_argument("--format", choices=("versioned", "calendar", "rolling"), default="versioned")
        compile_cmd.add_argument("--allow-initial-release", action="store_true")
        compile_cmd.add_argument("--preserve-history", action="store_true")
        compile_cmd.add_argument("--date", required=True)
        compile_cmd.add_argument("--extra-sections", default="")
        compile_cmd.set_defaults(func=cmd_compile)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
