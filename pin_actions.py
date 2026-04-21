#!/usr/bin/env python3
"""
Pin GitHub Actions uses: references to exact commit SHAs.

For each `uses:` line in workflow YAML files, this script:
  - Resolves version tags (e.g. @v6, @0.35.0) to the latest patch SHA
    in the same major (or major+minor) series.
  - Updates already-pinned SHA refs (@SHA #vX.Y.Z) if a newer patch exists.
  - Skips branch refs (main, master, releases/v1, etc.) and reusable workflows.
  - Notifies when a newer major version is available beyond the current series.

Usage:
    uv run pin-actions [--check] [--update-series | --update-latest] [--token TOKEN] [PATH ...]

Options:
    --update-series   Pin to latest within the same major series (default).
    --update-latest   Pin to globally latest tag, crossing major versions.
    --check           Report without modifying files; exit 1 if anything outdated.
    --token           GitHub token (fallback: GITHUB_TOKEN env var).
    PATH              Files or directories to scan (default: .github/workflows).
"""

import argparse
import glob
import os
import re
import sys
import tempfile
from dataclasses import dataclass
from typing import Optional

import requests
from rich.console import Console
from rich.rule import Rule
from rich.text import Text

console = Console(highlight=False)

# ---------------------------------------------------------------------------
# Regex constants
# ---------------------------------------------------------------------------

USES_LINE_RE = re.compile(
    r"^(?P<indent>[ \t]*)uses:\s+"
    r"(?P<quote>[\"']?)"
    r"(?P<ref>[^\s'\"#]+)"
    r"(?P=quote)"
    r"(?P<comment_suffix>[ \t]*(?:#[^\n]*)?)$",
    re.MULTILINE,
)

SHA_RE = re.compile(r"^[0-9a-f]{40}$", re.IGNORECASE)
SEMVER_RE = re.compile(r"^(v?)(\d+)(?:\.(\d+))?(?:\.(\d+))?$")
VERSION_FROM_COMMENT_RE = re.compile(r"#\s*(v?\d+(?:\.\d+){0,2})\b")

# ---------------------------------------------------------------------------
# In-memory tag cache
# ---------------------------------------------------------------------------
_TAG_CACHE: dict[str, list[dict]] = {}


# ---------------------------------------------------------------------------
# Result data classes
# ---------------------------------------------------------------------------

@dataclass
class Change:
    slug: str           # e.g. "docker/build-push-action"
    old_pin: str        # e.g. "v6" or "abc123… #v6.0.0"
    new_sha: str        # full 40-char SHA that will be/was written
    new_version: str    # e.g. "v6.19.2"
    # Set only in series mode when a newer major also exists (not applied)
    global_sha: Optional[str] = None
    global_version: Optional[str] = None


@dataclass
class Skip:
    ref: str
    reason: str
    kind: str  # 'branch' | 'reusable' | 'local' | 'warning' | 'error'


@dataclass
class Notice:
    """Action is already at series-latest but a newer major version exists."""
    slug: str
    current_pin: str      # display string, e.g. "abc12345… #v6.0.2"
    series_sha: str       # current SHA (already the series-latest)
    series_version: str   # e.g. "v6.0.2"
    global_sha: str       # SHA of the newer major tag
    global_version: str   # e.g. "v7.0.1"


# ---------------------------------------------------------------------------
# Semver helpers
# ---------------------------------------------------------------------------

def parse_semver_tag(tag_name: str) -> Optional[tuple[int, int, int]]:
    """Parse a tag name into a comparable (major, minor, patch) tuple."""
    m = SEMVER_RE.match(tag_name)
    if not m:
        return None
    _, major, minor, patch = m.groups()
    return (int(major), int(minor or 0), int(patch or 0))


def get_series(pin: str) -> tuple[tuple[int, ...], bool]:
    """
    Derive the version series constraint and v-prefix flag from a pin string.

    Rules:
      v6      (1-part, v-prefix)  → series=(6,),    has_v=True   — update within v6.*.*
      v4.2    (2-part, v-prefix)  → series=(4,2),   has_v=True   — update within v4.2.*
      v6.0.0  (3-part, v-prefix)  → series=(6,0),   has_v=True   — update within v6.0.*
      0.35.0  (no-v-prefix)       → series=(0,35),  has_v=False  — update within 0.35.*
    """
    m = SEMVER_RE.match(pin)
    if not m:
        raise ValueError(f"Not a semver pin: {pin!r}")

    v_prefix, major, minor, patch = m.groups()
    has_v = bool(v_prefix)
    parts = [int(x) for x in (major, minor, patch) if x is not None]
    num_parts = len(parts)

    if not has_v:
        series = tuple(parts[:2]) if num_parts >= 2 else (parts[0],)
    elif num_parts == 1:
        series = (parts[0],)
    elif num_parts == 2:
        series = (parts[0], parts[1])
    else:
        series = (parts[0], parts[1])

    return series, has_v


def find_best_tag(
    all_tags: list[dict],
    series: tuple[int, ...],
    has_v: bool,
) -> Optional[dict]:
    """Filter tags to the series + v-prefix convention, return highest semver."""
    candidates: list[tuple[tuple[int, int, int], dict]] = []
    for tag in all_tags:
        name = tag["name"]
        if has_v and not name.startswith("v"):
            continue
        if not has_v and name.startswith("v"):
            continue
        parsed = parse_semver_tag(name)
        if parsed is None:
            continue
        if parsed[: len(series)] != series:
            continue
        candidates.append((parsed, tag))

    if not candidates:
        return None
    return max(candidates, key=lambda x: x[0])[1]


def find_global_latest(all_tags: list[dict], has_v: bool) -> Optional[dict]:
    """Highest semver tag across ALL majors, respecting the v-prefix convention."""
    candidates: list[tuple[tuple[int, int, int], dict]] = []
    for tag in all_tags:
        name = tag["name"]
        if has_v and not name.startswith("v"):
            continue
        if not has_v and name.startswith("v"):
            continue
        parsed = parse_semver_tag(name)
        if parsed is None:
            continue
        candidates.append((parsed, tag))
    if not candidates:
        return None
    return max(candidates, key=lambda x: x[0])[1]


# ---------------------------------------------------------------------------
# Ref classification
# ---------------------------------------------------------------------------

def classify_ref(slug: str, pin: str) -> str:
    """Returns one of: 'local' | 'reusable' | 'branch' | 'pinned_sha' | 'semver'"""
    if slug.startswith("./"):
        return "local"
    if ".github/workflows/" in slug and slug.endswith((".yml", ".yaml")):
        return "reusable"
    if "/" in pin:
        return "branch"
    if SHA_RE.match(pin):
        return "pinned_sha"
    if SEMVER_RE.match(pin):
        return "semver"
    return "branch"


# ---------------------------------------------------------------------------
# GitHub API
# ---------------------------------------------------------------------------

def _github_session(token: str) -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "pin-actions/1.0",
        }
    )
    return session


_SESSION: Optional[requests.Session] = None


def fetch_all_tags(owner: str, repo: str) -> list[dict]:
    """Fetch all tags, paginating via the Link header."""
    assert _SESSION is not None
    url: Optional[str] = (
        f"https://api.github.com/repos/{owner}/{repo}/tags?per_page=100"
    )
    tags: list[dict] = []
    while url:
        resp = _SESSION.get(url, timeout=30)
        if resp.status_code == 404:
            raise requests.HTTPError(f"repo not found: {owner}/{repo}", response=resp)
        if resp.status_code in (401, 403):
            raise requests.HTTPError(f"auth error ({resp.status_code})", response=resp)
        if resp.status_code == 429:
            raise requests.HTTPError("rate limited (429)", response=resp)
        resp.raise_for_status()
        tags.extend(resp.json())
        url = resp.links.get("next", {}).get("url")
    return tags


def get_tags_cached(owner: str, repo: str) -> list[dict]:
    key = f"{owner}/{repo}"
    if key not in _TAG_CACHE:
        _TAG_CACHE[key] = fetch_all_tags(owner, repo)
    return _TAG_CACHE[key]


# ---------------------------------------------------------------------------
# Resolution helpers  (all return 5-tuples)
#
#   (series_sha, series_version, global_sha, global_version, warning)
#
# global_sha/global_version are set only when a strictly higher major exists.
# warning is set on API / parse failures; all other fields are None on error.
# series_sha is None when the action is already at the series-latest.
# ---------------------------------------------------------------------------

def resolve_semver(
    slug: str,
    pin: str,
) -> tuple[
    Optional[str],  # series_sha
    Optional[str],  # series_version
    Optional[str],  # global_sha
    Optional[str],  # global_version
    Optional[str],  # warning
]:
    slug_parts = slug.split("/")
    owner, repo = slug_parts[0], slug_parts[1]
    try:
        series, has_v = get_series(pin)
        tags = get_tags_cached(owner, repo)
        best = find_best_tag(tags, series, has_v)
        global_best = find_global_latest(tags, has_v)
    except requests.HTTPError as exc:
        return None, None, None, None, str(exc)
    except requests.RequestException as exc:
        return None, None, None, None, f"network error: {exc}"

    if best is None:
        return None, None, None, None, f"no tags found in series {pin!r}"

    series_sha = best["commit"]["sha"]
    series_version = best["name"]

    # Report global-latest whenever it resolves to a different commit than the series-latest
    global_sha = global_version = None
    if global_best is not None:
        g_parsed = parse_semver_tag(global_best["name"])
        if g_parsed is not None and global_best["commit"]["sha"] != series_sha:
            global_sha = global_best["commit"]["sha"]
            global_version = global_best["name"]

    return series_sha, series_version, global_sha, global_version, None


def resolve_pinned(
    slug: str,
    current_sha: str,
    current_version: str,
) -> tuple[
    Optional[str],  # new_sha (None = already at series-latest)
    Optional[str],  # new_version
    Optional[str],  # global_sha
    Optional[str],  # global_version
    Optional[str],  # warning
]:
    if not SEMVER_RE.match(current_version):
        return None, None, None, None, f"unrecognised version in comment: {current_version!r}"

    series_sha, series_version, global_sha, global_version, warning = resolve_semver(
        slug, current_version
    )
    if warning:
        return None, None, None, None, warning

    new_sha = None if series_sha == current_sha else series_sha
    new_version = None if new_sha is None else series_version

    return new_sha, new_version, global_sha, global_version, None


# ---------------------------------------------------------------------------
# File I/O
# ---------------------------------------------------------------------------

def write_file_atomic(filepath: str, content: str) -> None:
    dir_ = os.path.dirname(os.path.abspath(filepath))
    fd, tmp = tempfile.mkstemp(dir=dir_, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp, filepath)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Core file processing
# ---------------------------------------------------------------------------

def process_file(
    filepath: str,
    check_mode: bool,
    update_mode: str,  # 'series' | 'global'
) -> tuple[list[Change], list[Skip], list[Notice]]:
    """
    Scan one workflow file, resolve all `uses:` refs.
    Returns (changes, skips, notices). Writes file unless check_mode.
    """
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            original = f.read()
    except OSError as exc:
        console.print(f"[bold red]ERROR[/bold red] cannot read {filepath}: {exc}")
        return [], [], []

    changes: list[Change] = []
    skips: list[Skip] = []
    notices: list[Notice] = []

    matches = list(USES_LINE_RE.finditer(original))
    replacements: list[tuple[int, int, str]] = []

    for m in matches:
        indent = m.group("indent")
        ref = m.group("ref")
        comment_suffix = m.group("comment_suffix") or ""

        if "@" not in ref:
            continue
        slug, pin = ref.split("@", 1)

        kind = classify_ref(slug, pin)

        if kind == "local":
            skips.append(Skip(ref=ref, reason="local action", kind="local"))
            continue
        if kind == "reusable":
            skips.append(Skip(ref=ref, reason="reusable workflow", kind="reusable"))
            continue
        if kind == "branch":
            skips.append(Skip(ref=ref, reason="branch ref", kind="branch"))
            continue

        series_sha: Optional[str] = None
        series_version: Optional[str] = None
        global_sha: Optional[str] = None
        global_version: Optional[str] = None
        warning: Optional[str] = None
        old_pin: str = pin
        current_sha: Optional[str] = None  # only set for pinned_sha kind

        if kind == "semver":
            series_sha, series_version, global_sha, global_version, warning = (
                resolve_semver(slug, pin)
            )

        elif kind == "pinned_sha":
            vc = VERSION_FROM_COMMENT_RE.search(comment_suffix)
            if not vc:
                skips.append(Skip(
                    ref=ref,
                    reason="pinned SHA with no version comment",
                    kind="warning",
                ))
                continue
            current_sha = pin
            current_version = vc.group(1)
            old_pin = f"{pin[:8]}… #{current_version}"
            series_sha, series_version, global_sha, global_version, warning = (
                resolve_pinned(slug, pin, current_version)
            )

        if warning:
            skips.append(Skip(ref=ref, reason=warning, kind="warning"))
            continue

        # Determine which SHA to write based on update_mode
        if update_mode == "global" and global_sha is not None:
            write_sha = global_sha
            write_ver = global_version
            # In global mode the global info is already being applied — don't echo it back
            emit_global_sha = None
            emit_global_ver = None
        else:
            write_sha = series_sha
            write_ver = series_version
            # In series mode, surface global info as a hint only for strictly higher major
            g_p = parse_semver_tag(global_version or "")
            s_p = parse_semver_tag(series_version or "")
            has_higher_major = g_p is not None and s_p is not None and g_p[0] > s_p[0]
            emit_global_sha = global_sha if has_higher_major else None
            emit_global_ver = global_version if has_higher_major else None

        # Determine current effective SHA for comparison
        effective_current = current_sha if kind == "pinned_sha" else None

        if write_sha is None:
            # Already at series-latest (only happens for pinned_sha kind)
            if global_sha is not None and update_mode == "series":
                g_p = parse_semver_tag(global_version or "")
                c_p = parse_semver_tag(current_version or "")
                if g_p is not None and c_p is not None and g_p[0] > c_p[0]:
                    notices.append(Notice(
                        slug=slug,
                        current_pin=old_pin,
                        series_sha=current_sha,
                        series_version=series_version or "",
                        global_sha=global_sha,
                        global_version=global_version or "",
                    ))
            continue

        if effective_current is not None and write_sha == effective_current:
            # Global mode chose global_sha but it's the same as current (shouldn't happen normally)
            continue

        new_ref = f"{slug}@{write_sha} #{write_ver}"
        new_line = f"{indent}uses: {new_ref}\n"

        start, end = m.span()
        if original[end : end + 1] == "\n":
            end += 1
        replacements.append((start, end, new_line))
        changes.append(Change(
            slug=slug,
            old_pin=old_pin,
            new_sha=write_sha,
            new_version=write_ver,
            global_sha=emit_global_sha,
            global_version=emit_global_ver,
        ))

    if replacements and not check_mode:
        result = list(original)
        for start, end, replacement in sorted(replacements, reverse=True):
            result[start:end] = list(replacement)
        write_file_atomic(filepath, "".join(result))

    return changes, skips, notices


# ---------------------------------------------------------------------------
# Rich rendering
# ---------------------------------------------------------------------------

def render_file_results(
    filepath: str,
    changes: list[Change],
    skips: list[Skip],
    notices: list[Notice],
) -> None:
    filename = os.path.basename(filepath)
    relpath = os.path.relpath(filepath)

    console.print()
    console.print(Text.assemble(
        ("  ", ""),
        (f"📄 {filename}", "bold white"),
        (f"  {relpath}", "dim"),
    ))

    for change in changes:
        sha_short = change.new_sha[:12]
        line = Text.assemble(
            ("    ↑  ", "bold green"),
            (change.slug, "white"),
            ("  ", ""),
            (change.old_pin, "dim yellow"),
            ("  →  ", "dim"),
            (sha_short + "…", "bold green"),
            ("  ", ""),
            (f"#{change.new_version}", "green"),
        )
        console.print(line)

        if change.global_sha:
            # Series mode: newer major exists but was not applied
            hint = Text.assemble(
                ("         ↳ ", "dim cyan"),
                ("newer major available: ", "dim cyan"),
                (change.global_version or "", "bold cyan"),
                ("  [use --update-latest to apply]", "dim cyan"),
            )
            console.print(hint)

    for skip in skips:
        color = "yellow" if skip.kind == "warning" else "dim"
        bullet = "!  " if skip.kind == "warning" else "·  "
        bullet_color = "yellow" if skip.kind == "warning" else "dim"
        line = Text.assemble(
            (f"    {bullet}", bullet_color),
            (skip.ref, "dim"),
            ("  — ", "dim"),
            (skip.reason, color),
        )
        console.print(line)

    for notice in notices:
        line1 = Text.assemble(
            ("    ✓  ", "bold cyan"),
            (notice.slug, "white"),
            ("  ", ""),
            (notice.current_pin, "dim"),
            ("  — already at series latest ", "dim cyan"),
            (notice.series_version, "cyan"),
        )
        console.print(line1)
        line2 = Text.assemble(
            ("         ↳ ", "dim cyan"),
            ("newer major available: ", "dim cyan"),
            (notice.global_version, "bold cyan"),
            (f"  ({notice.global_sha[:12]}…)", "dim cyan"),
        )
        console.print(line2)
        line3 = Text.assemble(
            ("            ", ""),
            ("choose one and set it in the code, or run ", "dim"),
            ("--update-latest", "bold dim"),
            (" to apply automatically", "dim"),
        )
        console.print(line3)


def render_summary(
    total_changes: int,
    total_files: int,
    total_skips: int,
    total_warnings: int,
    total_notices: int,
    check_mode: bool,
) -> None:
    console.print()
    console.print(Rule(style="dim"))

    action_word = "would update" if check_mode else "updated"

    parts: list[tuple[str, str]] = [("  ", "")]
    parts.append((str(total_changes), "bold green"))
    parts.append((f" {action_word} in ", "dim"))
    parts.append((str(total_files), "bold white"))
    parts.append((" file(s)", "dim"))

    if total_skips:
        parts.append(("  ·  ", "dim"))
        parts.append((str(total_skips), "dim yellow"))
        parts.append((" skipped", "dim"))

    if total_warnings:
        parts.append(("  ·  ", "dim"))
        parts.append((str(total_warnings), "bold yellow"))
        parts.append((" warnings", "yellow"))

    if total_notices:
        parts.append(("  ·  ", "dim"))
        parts.append((str(total_notices), "bold cyan"))
        parts.append((" newer major(s) available", "cyan"))

    console.print(Text.assemble(*parts))
    console.print()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def collect_files(paths: list[str]) -> list[str]:
    if not paths:
        paths = [".github/workflows"]
    files: list[str] = []
    for p in paths:
        if os.path.isfile(p):
            files.append(p)
        elif os.path.isdir(p):
            files.extend(sorted(glob.glob(os.path.join(p, "*.yml"))))
            files.extend(sorted(glob.glob(os.path.join(p, "*.yaml"))))
        else:
            console.print(f"[yellow]WARNING[/yellow] path not found: {p}")
    return sorted(set(files))


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Pin GitHub Actions uses: refs to exact commit SHAs.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Report without modifying files; exit 1 if anything is outdated.",
    )

    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--update-series",
        action="store_true",
        help="Pin to latest within the same major series (default behaviour).",
    )
    mode_group.add_argument(
        "--update-latest",
        action="store_true",
        help="Pin to globally latest tag, crossing major versions if needed.",
    )

    parser.add_argument(
        "--token",
        metavar="TOKEN",
        help="GitHub API token (fallback: GITHUB_TOKEN env var).",
    )
    parser.add_argument(
        "paths",
        nargs="*",
        metavar="PATH",
        help="Files or directories to scan (default: .github/workflows).",
    )
    args = parser.parse_args()

    token = args.token or os.environ.get("GITHUB_TOKEN", "")
    if not token:
        console.print("[bold red]Error:[/bold red] a GitHub token is required.")
        console.print("Pass [bold]--token TOKEN[/bold] or set [bold]GITHUB_TOKEN[/bold].")
        sys.exit(1)

    update_mode = "global" if args.update_latest else "series"

    global _SESSION
    _SESSION = _github_session(token)

    files = collect_files(args.paths)
    if not files:
        console.print("[red]No workflow files found.[/red]")
        sys.exit(1)

    if args.check and update_mode == "global":
        mode_note = " [dim](check — global mode, no files modified)[/dim]"
    elif args.check:
        mode_note = " [dim](check mode — no files modified)[/dim]"
    elif update_mode == "global":
        mode_note = " [dim](applying globally latest tags)[/dim]"
    else:
        mode_note = ""

    console.print(Rule(style="dim"))
    console.print(
        f"  [bold]pin-actions[/bold]  scanning [bold white]{len(files)}[/bold white] file(s){mode_note}"
    )

    total_changes = 0
    total_files_changed = 0
    total_skips = 0
    total_warnings = 0
    total_notices = 0
    any_outdated = False

    for filepath in files:
        changes, skips, notices = process_file(filepath, args.check, update_mode)

        warnings = [s for s in skips if s.kind == "warning"]
        non_warning_skips = [s for s in skips if s.kind != "warning"]

        if changes or skips or notices:
            render_file_results(filepath, changes, skips, notices)

        if changes:
            total_changes += len(changes)
            total_files_changed += 1
            any_outdated = True

        if notices:
            total_notices += len(notices)
            any_outdated = True  # notices require human decision in --check mode

        total_skips += len(non_warning_skips)
        total_warnings += len(warnings)
        if warnings and args.check:
            any_outdated = True

    render_summary(
        total_changes=total_changes,
        total_files=total_files_changed,
        total_skips=total_skips,
        total_warnings=total_warnings,
        total_notices=total_notices,
        check_mode=args.check,
    )

    if args.check and any_outdated:
        sys.exit(1)


if __name__ == "__main__":
    main()
