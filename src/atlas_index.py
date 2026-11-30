#!/usr/bin/env python3
"""atlas — index every Markdown/HTML artifact under the scanned roots.

Running `atlas` walks ROOTS, diffs the result against the previous run kept in
STATE, and rewrites OUTPUT (~/atlas.html). Files that disappeared become
tombstones in the Removed section instead of vanishing from the index.

`atlas review <path>...` acknowledges artifacts (and clears their in-file
review marker) so they leave the inbox at the top of the index.

`atlas send` publishes the review inbox to a private git repo configured under
`send.targets` in config.json.

`atlas --self-test` runs the assert-based checks of the parsing logic.
"""

from __future__ import annotations

import calendar
import contextlib
import hashlib
import html
import http.client
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import unquote

HOME = Path.home()

# Scanned roots, in display order. Add a root by adding a line here.
ROOTS: tuple[tuple[str, Path], ...] = (
    ("dev", HOME / "dev"),
    ("learning", HOME / "learning"),
    ("Downloads", HOME / "Downloads"),
    ("dot-files", HOME / "dot-files"),
)

# Directory basenames never descended into. Add an exclusion by adding a name.
EXCLUDE_DIRS = {
    ".git", "node_modules", ".build", "target", "dist", "build", "vendor",
    ".venv", "venv", ".worktrees", "site-packages", "Pods", ".next",
    "__pycache__", ".cache", "bin",
}

# Whole subtrees to skip (full paths, not names) and single files to ignore.
EXCLUDE_PATHS = {
    HOME / "dev" / "obsidian-notes",
    HOME / "dev" / "resume" / "sources",
    HOME / "dot-files" / "scripts",
}
EXCLUDE_FILES = {HOME / "atlas.html"}

INDEX_EXTS = {".md", ".markdown", ".html", ".htm"}
HTML_EXTS = {".html", ".htm"}
MD_EXTS = {".md", ".markdown"}

DOC_NAMES = {
    "readme.md", "license.md", "licence.md", "changelog.md", "contributing.md",
    "code_of_conduct.md", "security.md", "agents.md", "support.md",
    "skill.md", "pull_request_template.md", "issue_template.md",
}

OUTPUT = HOME / "atlas.html"
STATE = HOME / ".config" / "atlas" / "state.json"
STATE_KEYS = ("title", "summary", "project", "kind", "first_seen", "last_seen", "removed_on")
PREVIEW_DIR = HOME / ".cache" / "atlas" / "preview"
ARCHIVE = HOME / "archive"
MANIFEST = HOME / ".config" / "atlas" / "archive.json"

# Preview rendering is one cmark process per file; a handful in flight hides the
# fork cost without hammering the machine.
WORKERS = min(8, os.cpu_count() or 4)

# The readdir of an unhealthy directory can block forever, so a root that overruns
# is skipped for this run instead of hanging the whole index.
WALK_TIMEOUT = 20  # seconds before a wedged root is skipped for this run

CONFIG = HOME / ".config" / "atlas" / "config.json"


def apply_config(path: Path = CONFIG) -> None:
    """Let `config.json` override ROOTS, EXCLUDE_PATHS, OUTPUT and ARCHIVE.

    Absent config, the defaults above stand. Malformed config warns and keeps
    the defaults rather than failing the whole run.
    """
    global ROOTS, EXCLUDE_PATHS, OUTPUT, ARCHIVE
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except (OSError, ValueError) as err:
        print(f"atlas: ignoring bad config {path}: {err}", file=sys.stderr)
        return
    if "roots" in cfg:
        ROOTS = tuple(
            (name, Path(raw).expanduser()) for name, raw in cfg["roots"].items()
        )
    if "exclude_paths" in cfg:
        EXCLUDE_PATHS = {Path(raw).expanduser() for raw in cfg["exclude_paths"]}
    if "output" in cfg:
        OUTPUT = Path(cfg["output"]).expanduser()
    if "archive" in cfg:
        ARCHIVE = Path(cfg["archive"]).expanduser()


apply_config()

# Markdown is rendered by GitHub's own renderer so previews match github.com.
CMARK = "cmark-gfm"
CMARK_ARGS = [
    CMARK, "-e", "table", "-e", "strikethrough", "-e", "autolink",
    "-e", "tasklist", "-e", "tagfilter",
    # --unsafe keeps raw HTML in your own notes (<details>, <sub>); files are local.
    "--unsafe",
]

# Bump when the preview HTML changes shape; it is part of the preview cache key.
RENDER_VERSION = 2

SKIP_PREFIXES = ("http:", "https:", "mailto:", "data:", "javascript:")

# Review marker: `review: true` in leading Markdown front matter, or a meta tag
# anywhere in an HTML file. Attribute order and quoting are free; the name is
# matched case-insensitively.
FRONT_MATTER_RE = re.compile(
    r"\A---[ \t]*\r?\n(.*?)(^---[ \t]*$|^\.\.\.[ \t]*$)", re.MULTILINE | re.DOTALL
)
HTML_MARKER_LINE_RE = re.compile(
    r"(?im)^[ \t]*<meta\b(?=[^>]*\bname\s*=\s*[\"']?atlas-review[\"']?)[^>]*>[ \t]*\r?\n?"
)
HTML_MARKER_RE = re.compile(
    r"(?is)<meta\b(?=[^>]*\bname\s*=\s*[\"']?atlas-review[\"']?)[^>]*>"
)
REVIEW_VALUES = {"true", "yes", "1"}

MD_LINK_RE = re.compile(r"\]\(\s*([^)\s]+)")
MD_DEF_RE = re.compile(r"(?m)^[ \t]*\[[^\]]+\]:[ \t]*(\S+)")
MD_ANCHOR_RE = re.compile(r"(?is)<a\s[^>]*href\s*=\s*[\"']([^\"']+)[\"']")
HTML_LINK_RE = re.compile(r"(?is)(?:href|src)\s*=\s*[\"']([^\"']+)[\"']")
SCHEME_RE = re.compile(r"(?i)^(?:[a-z][a-z0-9+.-]*:|//)")
IMG_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
ATX_RE = re.compile(r"^#{1,6}\s+(.+?)\s*#*\s*$")
ATX_LINE_RE = re.compile(r"^#{1,6}\s")
LIST_RE = re.compile(r"^([-*+]|\d+[.)])\s")
HR_RE = re.compile(r"^([-*_=]\s*){3,}$")


# --- parsing -----------------------------------------------------------------


def strip_front_matter(text: str) -> str:
    """Drop a leading `---` ... `---`/`...` YAML block."""
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() in ("---", "..."):
                return "\n".join(lines[i + 1 :])
    return text


def is_review_line(line: str) -> bool:
    key, sep, _ = line.partition(":")
    return bool(sep) and key.strip().lower() == "review"


def has_marker(text: str, is_markdown: bool) -> bool:
    """True when the file carries the review marker agents add to new artifacts."""
    if not is_markdown:
        return HTML_MARKER_RE.search(text) is not None
    match = FRONT_MATTER_RE.match(text)
    if not match:
        return False
    return any(
        key.strip().lower() == "review"
        and value.strip().strip("\"'").lower() in REVIEW_VALUES
        for key, _, value in (line.partition(":") for line in match.group(1).splitlines())
    )


def strip_marker(text: str, is_markdown: bool) -> str:
    """Remove the review marker; front matter left empty goes with it."""
    if not is_markdown:
        return HTML_MARKER_RE.sub("", HTML_MARKER_LINE_RE.sub("", text))
    match = FRONT_MATTER_RE.match(text)
    if not match:
        return text
    lines = match.group(1).splitlines()
    keep = [line for line in lines if not is_review_line(line)]
    if len(keep) == len(lines):
        return text
    if not keep:
        return text[match.end() :].lstrip("\r\n")
    return "---\n" + "\n".join(keep) + "\n" + match.group(2) + text[match.end() :]


def strip_marker_file(path: Path) -> None:
    text = read_text(path)
    if text is None:
        return
    cleaned = strip_marker(text, path.suffix.lower() in MD_EXTS)
    if cleaned != text:
        path.write_text(cleaned, encoding="utf-8")


def clean_inline(text: str) -> str:
    """Strip inline Markdown down to plain readable text."""
    text = IMG_RE.sub(" ", text)
    text = LINK_RE.sub(r"\1", text)
    text = text.replace("**", "").replace("*", "").replace("`", "")
    return " ".join(text.split())


def truncate(text: str, limit: int = 180) -> str:
    """Collapse whitespace and ellipsize at a word boundary, <= limit chars."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    if " " in cut:
        cut = cut[: cut.rfind(" ")]
    if not cut.strip():
        cut = text[: limit - 1]
    return cut.rstrip(" ,.;:-") + "…"


def markdown_title(text: str, stem: str) -> str:
    for line in strip_front_matter(text).splitlines():
        match = ATX_RE.match(line.strip())
        if match:
            return clean_inline(match.group(1)) or stem
    return stem


def markdown_summary(text: str, limit: int = 180) -> str:
    in_code = False
    for raw in strip_front_matter(text).splitlines():
        line = raw.strip()
        if line.startswith(("```", "~~~")):
            in_code = not in_code
            continue
        if in_code or not line:
            continue
        if line.startswith("<!--") or ATX_LINE_RE.match(line):
            continue
        if LIST_RE.match(line) or line.startswith("|") or HR_RE.match(line):
            continue
        if re.fullmatch(r"\[.*\]\(.*\)", line):  # badge- or link-only line
            continue
        cleaned = clean_inline(line.lstrip("#> ").strip())
        if cleaned:
            return truncate(cleaned, limit)
    return ""


def strip_html(text: str) -> str:
    """Remove script/style/comments/tags, unescape entities, collapse spaces."""
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", text)
    text = re.sub(r"(?s)<!--.*?-->", " ", text)
    block = r"p|br|div|li|ul|ol|h[1-6]|section|article|header|footer|tr|td|th|table|pre|blockquote|hr"
    text = re.sub(rf"(?is)</?(?:{block})\b[^>]*>", " ", text)
    text = re.sub(r"(?s)<[^>]+>", "", text)
    return " ".join(html.unescape(text).split())


def html_title(text: str, stem: str) -> str:
    for tag in ("title", "h1"):
        match = re.search(rf"(?is)<{tag}\b[^>]*>(.*?)</{tag}>", text)
        if match:
            found = strip_html(match.group(1))
            if found:
                return found
    return stem


def html_summary(text: str, limit: int = 180) -> str:
    body = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", text)
    body = re.sub(r"(?s)<!--.*?-->", " ", body)
    for match in re.finditer(r"(?is)<p\b[^>]*>(.*?)</p>", body):
        found = strip_html(match.group(1))
        if found:
            return truncate(found, limit)
    h1 = re.search(r"(?is)</h1>(.*)", body)
    return truncate(strip_html(h1.group(1)) if h1 else "", limit)


def classify(path: Path) -> str:
    if path.name.lower() in DOC_NAMES or ".github" in path.parts:
        return "doc"
    return "artifact"


def extract_links(text: str, is_markdown: bool) -> list[str]:
    """Internal .md/.html/.htm targets, decoded, with #anchor and ?query gone."""
    if is_markdown:
        found = [(m.start(), m.group(1)) for m in MD_LINK_RE.finditer(text)]
        found += [(m.start(), m.group(1)) for m in MD_ANCHOR_RE.finditer(text)]
        raw = [target for _, target in sorted(found)]
    else:
        raw = [m.group(1) for m in HTML_LINK_RE.finditer(text)]
    targets = []
    for raw_target in raw:
        target = html.unescape(raw_target).strip()
        if not target or target.startswith("#") or target.lower().startswith(SKIP_PREFIXES):
            continue
        target = unquote(target.split("#")[0].split("?")[0])
        if not target or Path(target).suffix.lower() not in INDEX_EXTS:
            continue
        targets.append(target)
    return targets


def link_refs(path: Path, text: str) -> list[str]:
    """Every raw reference in one artifact: href/src in HTML, links in Markdown."""
    if path.suffix.lower() in MD_EXTS:
        found = [(m.start(), m.group(1)) for m in MD_LINK_RE.finditer(text)]
        found += [(m.start(), m.group(1)) for m in MD_DEF_RE.finditer(text)]
        return [target for _, target in sorted(found)]
    return [m.group(1) for m in HTML_LINK_RE.finditer(text)]


def local_ref(raw: str) -> str | None:
    """A reference that points at a sibling on disk, or None for a URL/anchor.

    Drops the #fragment and ?query and decodes %20, so the result is a plain
    relative path ready to resolve against the artifact's own directory.
    """
    target = html.unescape(raw).strip()
    if not target or target.startswith("#") or SCHEME_RE.match(target):
        return None
    target = unquote(target.split("#")[0].split("?")[0]).strip()
    if not target or target.startswith("/"):
        return None
    return target


def split_ref(raw: str) -> tuple[str, str]:
    """A reference split into its path and the #fragment/?query that follows it."""
    cut = len(raw)
    for mark in ("#", "?"):
        found = raw.find(mark)
        if 0 <= found < cut:
            cut = found
    return raw[:cut], raw[cut:]


def check_links(path: Path, text: str, is_markdown: bool) -> tuple[int, list[str]]:
    missing: list[str] = []
    for target in extract_links(text, is_markdown):
        probe = Path(target) if target.startswith("/") else path.parent / target
        if not probe.exists() and target not in missing:
            missing.append(target)
    return len(missing), missing[:3]


def esc(text: str) -> str:
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def home_rel(path: Path) -> str:
    try:
        return "~/" + str(path.relative_to(HOME))
    except ValueError:
        return str(path)


# How a row turns a path into an href; `atlas send` swaps in page-relative ones.
Href = Callable[[Path], str]


def as_href(path: Path) -> str:
    """Default link target: a file:// URI, so the index works straight off disk."""
    return path.as_uri()


def root_of(path: Path) -> tuple[str, Path] | None:
    """Which scanned root owns `path` (tombstones derive this from the stored path)."""
    for label, root in ROOTS:
        if root in path.parents:
            return label, root
    return None


def fmt_mtime(mtime: float) -> str:
    return datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M")


# --- scanning ----------------------------------------------------------------


def walk_root(label: str, root: Path) -> list[tuple[str, Path]]:
    found: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        dirnames[:] = [
            name
            for name in dirnames
            if name not in EXCLUDE_DIRS and (here / name) not in EXCLUDE_PATHS
        ]
        for name in filenames:
            path = here / name
            if path.suffix.lower() in INDEX_EXTS and path not in EXCLUDE_FILES:
                found.append((label, path))
    return found


def iter_files(
    roots: list[tuple[str, Path]] | None = None,
) -> tuple[list[tuple[str, Path]], list[Path]]:
    """Walk every root in its own daemon thread; return (files, skipped roots).

    One global deadline, so N wedged roots cost ~WALK_TIMEOUT total. Daemon
    threads because a hung readdir must not block interpreter exit.
    """
    walked: dict[str, list[tuple[str, Path]]] = {}
    broken: set[str] = set()

    def record(label: str, root: Path) -> None:
        try:
            walked[label] = walk_root(label, root)
        except OSError:
            walked[label] = []
            broken.add(label)

    threads: list[tuple[str, Path, threading.Thread]] = []
    for label, root in roots or ROOTS:
        if not root.is_dir():
            continue
        thread = threading.Thread(target=record, args=(label, root), daemon=True)
        thread.start()
        threads.append((label, root, thread))

    deadline = time.monotonic() + WALK_TIMEOUT
    found: list[tuple[str, Path]] = []
    skipped: list[Path] = []
    for label, root, thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))
        if thread.is_alive():
            print(
                f"atlas: skipping {home_rel(root)}: still walking after {WALK_TIMEOUT}s",
                file=sys.stderr,
            )
            skipped.append(root)
            continue
        if label in broken:
            skipped.append(root)  # unreadable is not proof the files went away
            continue
        found.extend(walked.get(label, []))  # a crashed thread logs itself; keep going
    return found, skipped


def read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def scan() -> tuple[list[dict], list[Path]]:
    roots = dict(ROOTS)
    found, skipped = iter_files()
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        results = pool.map(lambda item: scan_one(item, roots), found)
        return [item for item in results if item is not None], skipped


def scan_one(found: tuple[str, Path], roots: dict[str, Path]) -> dict | None:
    label, path = found
    text = read_text(path)
    if text is None:
        return None
    is_md = path.suffix.lower() in MD_EXTS
    stem = path.stem
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    broken, missing = check_links(path, text, is_md)
    return {
        "path": path,
        "project": label,
        "rel": str(path.relative_to(roots[label])),
        "kind": classify(path),
        "title": markdown_title(text, stem) if is_md else html_title(text, stem),
        "summary": markdown_summary(text) if is_md else html_summary(text),
        "mtime": mtime,
        "broken": broken,
        "missing": missing,
        "marked": has_marker(text, is_md),
        "story": detect_story(path, text, is_md),
    }


# --- state -------------------------------------------------------------------


def load_state() -> dict[str, dict]:
    try:
        data = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, dict):
        return {}
    return files


def save_state(files: dict[str, dict]) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps({"version": 2, "files": files}, indent=2, sort_keys=True)
    try:
        # Palette keys its cache on the file's mtime; an identical rewrite would
        # make it re-read every entry for nothing.
        if STATE.read_text(encoding="utf-8") == data:
            return
    except OSError:
        pass
    STATE.write_text(data, encoding="utf-8")


def reconcile(
    items: list[dict], state: dict[str, dict], skipped: tuple[Path, ...] | list[Path] = ()
) -> tuple[dict[str, dict], list[dict]]:
    """Merge today's scan into the state; return (new state, tombstones)."""
    today = date.today().isoformat()
    merged: dict[str, dict] = {}
    for item in items:
        key = str(item["path"])
        previous = state.get(key, {})
        merged[key] = {
            "title": item["title"],
            "summary": item["summary"],
            "project": item["project"],
            "kind": item["kind"],
            "first_seen": previous.get("first_seen") or today,
            "last_seen": today,
            "removed_on": None,
        }
    tombstones = []
    live = [root for _, root in ROOTS if root.is_dir()]
    for key, entry in state.items():
        if key in merged:
            continue
        # A vanished root must not tombstone its whole subtree (unmounted/moved dir):
        # keep those entries untouched until the root is back.
        if not any(root in Path(key).parents for root in live):
            merged[key] = entry
            continue
        # Nor does a root skipped this run (wedged or unreadable walk) prove deletion.
        if any(root in Path(key).parents for root in skipped):
            merged[key] = entry
            continue
        tomb = {k: entry.get(k) for k in STATE_KEYS}
        tomb["removed_on"] = tomb.get("removed_on") or today
        merged[key] = tomb
        tombstones.append({**tomb, "path": key})
    return merged, tombstones


def inbox_items(items: list[dict]) -> list[dict]:
    """Only artifacts an agent explicitly marked; nothing queues by default."""
    return [item for item in items if item["kind"] == "artifact" and item.get("marked")]


# --- archive -----------------------------------------------------------------

AGE_RE = re.compile(r"\A(\d+)([mwd])\Z")
STORY_RE = re.compile(r"\b([A-Za-z]{2,6})-(\d{1,6})\b")
# Ticket ids become directory names, so only the canonical shape is accepted.
STORY_ID_RE = re.compile(r"[A-Za-z]{2,6}-\d{1,6}")
# Same tag shape as the review marker, but carrying an id in `content`.
HTML_STORY_RE = re.compile(
    r"(?is)<meta\b(?=[^>]*\bname\s*=\s*[\"']?atlas-story[\"']?)[^>]*>"
)
HTML_CONTENT_RE = re.compile(r"(?is)\bcontent\s*=\s*(?:([\"'])(.*?)\1|([^\s>\"']+))")
BUCKETS = ("quarter", "month", "week", "story")


def parse_age(value: str, today: date | None = None) -> date:
    """Cutoff date for `--older-than`: <N>m months, <N>w weeks, <N>d days or YYYY-MM-DD."""
    today = today or date.today()
    match = AGE_RE.match(value)
    if not match:
        try:
            return date.fromisoformat(value)
        except ValueError:
            raise ValueError(value) from None
    count, unit = int(match.group(1)), match.group(2)
    if unit == "d":
        return today - timedelta(days=count)
    if unit == "w":
        return today - timedelta(weeks=count)
    # Calendar months, clamping the day (31 May - 6m = 30 Nov).
    month = today.month - count
    year = today.year + (month - 1) // 12
    month = (month - 1) % 12 + 1
    return date(year, month, min(today.day, calendar.monthrange(year, month)[1]))


def bucket_for(when: date, by: str = "quarter") -> str:
    """Bucket name for a date; `story` falls back to the quarter."""
    if by == "month":
        return when.strftime("%Y-%m")
    if by == "week":
        iso = when.isocalendar()
        return f"{iso.year}-W{iso.week:02d}"
    return f"{when.year}-Q{(when.month - 1) // 3 + 1}"


def normalize_story(value: str) -> str | None:
    """A ticket id in canonical uppercase form, or None."""
    text = value.strip().strip("\"'").strip().upper()
    return text if STORY_ID_RE.fullmatch(text) else None


def story_of(path: Path) -> str | None:
    """Ticket id (PER-1234) found anywhere in the path, uppercased."""
    match = STORY_RE.search(str(path))
    return normalize_story(match.group(0)) if match else None


def story_from_text(text: str, is_md: bool) -> str | None:
    """Ticket id from front matter (`story:`/`ticket:`) or an atlas-story meta tag."""
    if is_md:
        block = FRONT_MATTER_RE.match(text)
        if not block:
            return None
        for line in block.group(1).splitlines():
            key, sep, value = line.partition(":")
            if sep and key.strip().lower() in ("story", "ticket"):
                found = normalize_story(value)
                if found:
                    return found
        return None
    for tag in HTML_STORY_RE.finditer(text):
        content = HTML_CONTENT_RE.search(tag.group(0))
        if content:
            found = normalize_story(content.group(2) or content.group(3))
            if found:
                return found
    return None


def detect_story(path: Path, text: str, is_md: bool) -> str | None:
    """Front matter first, then an HTML meta tag, then an id in the path."""
    return story_from_text(text, is_md) or story_of(path)


def dest_for(bucket: str, path: Path) -> Path:
    """Story buckets are flat; date buckets mirror the path under HOME."""
    if bucket.startswith("stories/"):
        return ARCHIVE / bucket / path.name
    return ARCHIVE / bucket / path.relative_to(HOME)


def in_repo(path: Path) -> bool:
    """True when a `.git` entry sits in the file's directory or an ancestor up to HOME."""
    for parent in path.parents:
        if (parent / ".git").exists():
            return True
        if parent == HOME:
            break
    return False


def unique_dest(dest: Path) -> Path:
    """First free path: `dest`, then `dest-1`, `dest-2`, ... before the suffix."""
    if not dest.exists():
        return dest
    n = 1
    while True:
        candidate = dest.with_name(f"{dest.stem}-{n}{dest.suffix}")
        if not candidate.exists():
            return candidate
        n += 1


def human_size(size: float) -> str:
    """B/KB/MB with one decimal from 1 KB, and no trailing `.0`."""
    if size < 1024:
        return f"{int(size)} B"
    if size < 1024 * 1024:
        value, unit = size / 1024, "KB"
    else:
        value, unit = size / (1024 * 1024), "MB"
    text = f"{value:.1f}"
    return f"{text.removesuffix('.0')} {unit}"


def prune_empty(start: Path) -> None:
    """rmdir directories the move emptied, walking up but never past its root."""
    found = root_of(start)
    if found is None:
        return
    _, root = found
    current = start
    while current != root:
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


def load_manifest() -> dict:
    """Archive manifest; a missing or corrupt file reads as empty."""
    try:
        data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"version": 1, "items": []}
    except (OSError, ValueError) as err:
        print(f"atlas: ignoring bad manifest {MANIFEST}: {err}", file=sys.stderr)
        return {"version": 1, "items": []}
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return {"version": 1, "items": []}
    return {"version": 1, "items": [i for i in items if isinstance(i, dict)]}


def save_manifest(items: list[dict]) -> None:
    """Write the manifest atomically: a temp file beside it, then os.replace."""
    MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(
        {"version": 1, "items": sorted(items, key=lambda i: i.get("dest", ""))},
        indent=2,
    )
    fd, tmp = tempfile.mkstemp(dir=MANIFEST.parent, prefix=".archive-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
        os.replace(tmp, MANIFEST)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# --- rendering ---------------------------------------------------------------

THEME = """
:root{color-scheme:dark;--bg:#0f1113;--panel:#171a1d;--line:#2a2f33;--text:#d8dde2;--dim:#8b959d;
--accent:#6ea8fe;--ok:#4ec9a5;--warn:#e0b341;--bad:#e06c75;
--fg:var(--text);--muted:var(--dim);--card:var(--panel);--link:var(--accent);
--badge:var(--warn);--soft:#1a1e21}
*{box-sizing:border-box}
html{background:var(--bg)}
body{margin:0 auto;max-width:62rem;padding:2rem 1.5rem 5rem;background:var(--bg);color:var(--text);
font:15px/1.6 ui-monospace,"SF Mono",SFMono-Regular,Menlo,monospace}
main{max-width:62rem;margin:0 auto}
h1,h2,h3,h4{line-height:1.25}
h1{font-size:1.35rem;margin:0 0 .35rem;letter-spacing:-.01em}
h2{font-size:1.05rem;margin:2.25rem 0 .6rem;padding-bottom:.3rem;border-bottom:1px solid var(--line)}
h3{font-size:.95rem;margin:1.5rem 0 .4rem;color:var(--dim);font-weight:600}
p,li{color:var(--text)}
a{color:var(--accent)}
a:hover{text-decoration:underline}
code{background:#101315;border:1px solid var(--line);border-radius:4px;padding:.05em .35em;font-size:.9em}
code,th,td{overflow-wrap:anywhere}
p,li,blockquote,summary,h1,h2,h3,h4{overflow-wrap:break-word}
pre{background:#101315;border:1px solid var(--line);border-radius:6px;padding:.7rem .85rem;
overflow-x:auto;font-size:.88em;margin:.6rem 0}
pre code{background:none;border:none;padding:0}
table{width:100%;border-collapse:collapse;margin:.75rem 0;font-size:.92em}
th,td{text-align:left;padding:.45rem .6rem;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--dim);font-weight:600;font-size:.85em;text-transform:uppercase;letter-spacing:.04em}
tr:last-child td{border-bottom:none}
blockquote{margin:1rem 0;padding:.5rem .9rem;border-left:3px solid var(--line);color:var(--dim)}
hr{border:0;border-top:1px solid var(--line);margin:2rem 0}
img,video,svg{max-width:100%;height:auto}
input,textarea,select,button{font:inherit;color:var(--text);background:#101315;
border:1px solid var(--line);border-radius:5px}
button,select{cursor:pointer;background:var(--panel)}
input:focus,textarea:focus,select:focus{outline:none;border-color:var(--accent)}
input[type=checkbox],input[type=radio]{accent-color:var(--accent)}
button.primary,.opt.on{color:var(--bg)}
::selection{background:var(--accent);color:var(--bg)}
@media (max-width:600px){body{padding:20px 14px 48px}}
"""

# The block `atlas theme` injects into standalone HTML artifacts.
THEME_RE = re.compile(r"<style data-atlas-theme>.*?</style>", re.DOTALL)
THEME_BLOCK = f'<style data-atlas-theme>\n{THEME}\n</style>'
# The injected block plus the prettier opt-out line above it, so a formatter leaves
# the one-line rules alone. Matching it as a unit keeps a re-run from stacking comments.
THEMED_RE = re.compile(
    r"(?:<!-- prettier-ignore -->\s*)?<style data-atlas-theme>.*?</style>", re.DOTALL
)
VIEWPORT_RE = re.compile(r"""<meta[^>]*name=["']viewport["']""", re.IGNORECASE)
VIEWPORT_META = '<meta name="viewport" content="width=device-width, initial-scale=1">'

# Inline so the index stays a single file; a globe in the house accent.
FAVICON = (
    "data:image/svg+xml,"
    "%3Csvg xmlns='http://www.w3.org/2000/svg' width='32' height='32' viewBox='0 0 32 32'%3E"
    "%3Crect width='32' height='32' rx='7' fill='%230f1113'/%3E"
    "%3Cg fill='none' stroke='%236ea8fe' stroke-width='2'%3E"
    "%3Ccircle cx='16' cy='16' r='9'/%3E"
    "%3Cellipse cx='16' cy='16' rx='4' ry='9'/%3E"
    "%3Cpath d='M7 16h18'/%3E%3C/g%3E%3C/svg%3E"
)

CSS = THEME + """
header{border-bottom:1px solid var(--line);padding-bottom:1rem;margin-bottom:1rem}
h1{font-size:1.35rem;margin:0 0 .35rem}
h2{font-size:1.05rem;margin:1.6rem 0 .5rem;padding-bottom:.3rem}
.meta{margin:2px 0;color:var(--muted);font-size:14px}
code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:13px}
.controls{display:flex;gap:8px;flex-wrap:wrap;margin:2px 0 6px}
#q{flex:1 1 260px;padding:9px 12px;color:inherit;background:var(--card);
border:1px solid var(--line);border-radius:6px;font:inherit;font-size:15px}
#sort{padding:9px 10px;color:inherit;background:var(--card);border:1px solid var(--line);
border-radius:6px;font:inherit;font-size:14px}
#q:focus,#sort:focus{outline:2px solid var(--link);outline-offset:1px}
#none{color:var(--muted);padding:22px 0}
.root{margin:14px 0}
.root>summary{cursor:pointer;font-weight:600;font-size:16px;padding:8px 2px;
border-bottom:1px solid var(--line)}
.root>summary .count,.rbody{padding:2px 0 0 8px}
.project{margin:8px 0;border:1px solid var(--line);border-radius:6px;background:var(--card)}
.project>summary{padding:8px 14px;cursor:pointer;font-weight:600;font-size:14px}
.project>summary .count{font-weight:400;color:var(--muted);font-size:13px;margin-left:10px}
.pbody{padding:0 14px 10px}
details.docs{margin:10px 0 4px}
details.docs>summary{cursor:pointer;color:var(--muted);font-size:14px;padding:4px 0}
table.t{width:100%;border-collapse:collapse;table-layout:fixed}
table.t th{text-align:left;padding:6px 10px;border-bottom:1px solid var(--line);font-weight:600;
font-size:11px;letter-spacing:.06em;text-transform:uppercase;color:var(--muted)}
table.t td{padding:9px 10px;border-bottom:1px solid var(--soft);vertical-align:top}
table.t tr:last-child td{border-bottom:none}
table.t tr[hidden]{display:none}
td.ttl{width:34%}
td.when{width:112px}
a.t{font-weight:600;color:var(--link);text-decoration:none}
a.t:hover{text-decoration:underline}
.path{display:block;color:var(--muted);font-size:12px;margin-top:2px;word-break:break-all;text-decoration:none}
a.path:hover{color:var(--link);text-decoration:underline}
.sum{color:var(--fg);opacity:.82;font-size:13px}
time{font-variant-numeric:tabular-nums;white-space:nowrap;color:var(--muted);font-size:13px}
.badge{color:var(--badge);font-weight:600;white-space:nowrap;font-size:13px}
.tomb s{color:var(--muted)}
.tomb .sum{opacity:.65}
@media (max-width:600px){body{padding:20px 14px 48px}td.ttl{width:auto}td.when{width:90px}}
@media (max-width:480px){
  table.t,table.t tbody,table.t tr,table.t td{display:block;width:auto}
  table.t thead{display:none}
  table.t tr{padding:9px 4px;border-bottom:1px solid var(--line)}
  table.t td{padding:2px 0;border:0}
  table.t td.sum{padding-top:6px}
  #q{flex:1 1 100%}
}
"""

PREVIEW_CSS = THEME + """
article{max-width:62rem;margin:0 auto}
footer{max-width:62rem;margin:2.5rem auto 0;padding:1rem 0 0;font-size:.85em;color:var(--dim);
border-top:1px solid var(--line)}
"""

JS = """
const q=document.getElementById('q'),rows=[...document.querySelectorAll('#artifacts .row')];
const none=document.getElementById('none'),roots=[...document.querySelectorAll('#groups .root')];
const projects=[...document.querySelectorAll('#groups .project')];
const docsets=[...document.querySelectorAll('#groups details.docs')];
const groups=document.getElementById('groups'),flat=document.getElementById('flat');
const flatBody=flat.querySelector('tbody'),sortSel=document.getElementById('sort');
const store={get(k){try{return localStorage.getItem('atlas:'+k)}catch(e){return null}},
set(k,v){try{localStorage.setItem('atlas:'+k,v)}catch(e){}}};
const coll=new Intl.Collator(undefined,{numeric:true,sensitivity:'base'});
const byName=(a,b)=>coll.compare(a.dataset.title,b.dataset.title);
const byTime=(a,b)=>b.dataset.mtime-a.dataset.mtime;
const topFirst=(a,b)=>(a.dataset.top?-1:0)-(b.dataset.top?-1:0);
const defOpen=d=>d.dataset.open==='1';
// A filter hit opens the section; otherwise the stored choice wins, then the markup default.
const isOpen=(d,hit)=>hit||(store.get(d.dataset.key)??(defOpen(d)?'1':'0'))==='1';
function apply(){const v=q.value.trim().toLowerCase();let shown=0;
for(const r of rows){const hit=!v||r.dataset.search.includes(v);r.hidden=!hit;if(hit)shown++;}
for(const p of projects){const hit=!!p.querySelector('.row:not([hidden])');
p.hidden=!hit;p.open=isOpen(p,!!v&&hit);}
for(const r of roots){const hit=!!r.querySelector('.row:not([hidden])');
r.hidden=!hit;r.open=isOpen(r,!!v&&hit);}
for(const d of docsets){const hit=!!d.querySelector('.row:not([hidden])');
d.open=isOpen(d,!!v&&hit);}
none.hidden=shown>0;}
function layout(){const mode=sortSel.value,flatMode=mode.endsWith('-flat');
const cmp=mode.startsWith('name')?byName:byTime;
const subCmp=mode.startsWith('name')?(a,b)=>coll.compare(a.dataset.name,b.dataset.name)
:(a,b)=>b.dataset.newest-a.dataset.newest;
flat.hidden=!flatMode;groups.hidden=flatMode;
if(flatMode){
for(const r of rows){if(r.closest('#inbox')||r.parentNode===flatBody)continue;if(!r._home)r._home=r.parentNode;
if(r.parentNode!==flatBody)flatBody.appendChild(r);}
for(const r of [...flatBody.children].sort(cmp))flatBody.appendChild(r);
}else{
for(const r of rows)if(r._home&&r.parentNode!==r._home)r._home.appendChild(r);
for(const tb of document.querySelectorAll('#groups tbody')){
for(const r of [...tb.children].sort(cmp))tb.appendChild(r);}
for(const sec of [...groups.children].sort((a,b)=>(a.dataset.pin?-1:0)-(b.dataset.pin?-1:0)||coll.compare(a.dataset.name,b.dataset.name)))
groups.appendChild(sec);
for(const sec of groups.children){
const subs=[...sec.querySelectorAll(':scope>.rbody>.project')];
subs.sort((a,b)=>topFirst(a,b)||subCmp(a,b));
for(const sub of subs)sec.querySelector(':scope>.rbody').appendChild(sub);}}
apply();}
q.addEventListener('input',apply);
sortSel.addEventListener('change',()=>{store.set('sort',sortSel.value);layout();});
const saved=store.get('sort');
if(saved&&[...sortSel.options].some(o=>o.value===saved))sortSel.value=saved;
for(const d of document.querySelectorAll('details[data-key]')){
const s=store.get(d.dataset.key);if(s==='1')d.open=true;else if(s==='0')d.open=false;
d.querySelector('summary').addEventListener('click',()=>store.set(d.dataset.key,d.open?'0':'1'));}
layout();
"""


def row_html(item: dict, sub: str = "", href: Href = as_href) -> str:
    path: Path = item["path"]
    rel = item["rel"][len(sub) + 1:] if sub and item["rel"].startswith(sub + "/") else item["rel"]
    search = esc(
        " ".join([item["title"], home_rel(path), item["rel"], item["summary"]]).lower()
    )
    if item.get("removed_on"):
        return (
            f'<tr class="row tomb" data-search="{search}">'
            f'<td class="ttl"><s>{esc(item["title"])}</s>'
            f'<span class="path">{esc(rel)}</span></td>'
            f'<td class="when"><time>{esc(item["removed_on"])}</time></td>'
            f'<td class="sum">{esc(item["summary"])}</td>'
            f"</tr>"
        )
    badge = ""
    if item["broken"]:
        missing = esc(", ".join(item["missing"]))
        badge = f' <span class="badge" title="missing: {missing}">⚠ {item["broken"]} broken</span>'
    summary = esc(item["summary"]) + badge
    target = item.get("preview") or path
    return (
        f'<tr class="row" data-search="{search}" data-title="{esc(item["title"].lower())}"'
        f' data-mtime="{int(item["mtime"])}">'
        f'<td class="ttl"><a class="t" href="{esc(href(target))}" title="{esc(path)}">'
        f'{esc(item["title"])}</a>'
        f'<a class="path" href="{esc(href(path))}" title="source: {esc(path)}">'
        f"{esc(rel)}</a></td>"
        f'<td class="when"><time>{fmt_mtime(item["mtime"])}</time></td>'
        f'<td class="sum">{summary}</td>'
        f"</tr>"
    )


def table_html(headers: tuple[str, str, str], rows: list[str]) -> str:
    head = "".join(f"<th>{esc(h)}</th>" for h in headers)
    return (
        f'<table class="t"><thead><tr>{head}</tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table>'
    )


def proj_html(
    root: str,
    sub: str,
    items: list[dict],
    when: str = "modified",
    prefix: str = "",
    label: str | None = None,
    open: bool = False,
    href: Href = as_href,
) -> str:
    """One project (or the root's top-level files) inside a root section."""
    items = sorted(items, key=lambda i: i["mtime"], reverse=True)
    artifacts = [i for i in items if i["kind"] == "artifact"]
    docs = [i for i in items if i["kind"] == "doc"]
    name = label or sub or "top level"
    # Inbox cards share a root, so their full label is the only unique key.
    key = name[2:] if label else (f"{root}/{sub}" if sub else f"{root}/.")
    top = ' data-top="1"' if not sub and not label else ""
    opened = ' data-open="1" open' if open else ""
    head = (
        f'<details class="project"{top}'
        f' data-key="{esc(prefix + key)}"'
        f' data-name="{esc(name.lower())}" data-newest="{int(items[0]["mtime"])}"'
        f"{opened}>"
        f'<summary>{esc(name)} <span class="count">{len(items)} '
        f"{'file' if len(items) == 1 else 'files'}</span></summary>"
        '<div class="pbody">'
    )
    body = ""
    if artifacts:
        body += table_html(
            ("artifact", when, "summary"),
            [row_html(i, sub, href) for i in artifacts],
        )
    if docs:
        body += (
            f'<details class="docs" data-key="{esc(prefix + key)}/docs">'
            f"<summary>repo docs ({len(docs)})</summary>"
            + table_html(
                ("artifact", when, "summary"),
                [row_html(i, sub, href) for i in docs],
            )
            + "</details>"
        )
    return head + body + "</div></details>"


def root_html(
    name: str,
    items: list[dict],
    when: str = "modified",
    prefix: str = "",
    href: Href = as_href,
) -> str:
    """One scanned root, split into its projects. Collapsed by default."""
    newest = max(i["mtime"] for i in items)
    groups: dict[str, list[dict]] = {}
    for item in items:
        parts = item["rel"].split("/")
        groups.setdefault(parts[0] if len(parts) > 1 else "", []).append(item)
    ordered = sorted(
        groups.items(),
        # The root's own top-level files always come first, then newest project.
        key=lambda kv: (kv[0] != "", -max(i["mtime"] for i in kv[1])),
    )
    body = "".join(
        proj_html(name, sub, rows, when, prefix, href=href) for sub, rows in ordered
    )
    return (
        f'<details class="root" data-key="{esc(prefix + "root:" + name)}"'
        f' data-name="{esc(name.lower())}"'
        f' data-newest="{int(newest)}">'
        f'<summary>~/{esc(name)} <span class="count">{len(items)} '
        f"{'file' if len(items) == 1 else 'files'} · {len(ordered)} "
        f"{'project' if len(ordered) == 1 else 'projects'}</span></summary>"
        f'<div class="rbody">{body}</div></details>'
    )


def inbox_html(items: list[dict], href: Href = as_href) -> str:
    """The review inbox root: one card per root/project, newest first; empty when clear."""
    if not items:
        return ""
    groups: dict[tuple[str, str], list[dict]] = {}
    for item in items:
        parts = item["rel"].split("/")
        groups.setdefault((item["project"], parts[0] if len(parts) > 1 else ""), []).append(item)
    cards = "".join(
        proj_html(
            root,
            "",
            rows,
            when="modified",
            prefix="inbox:",
            label=f"~/{root}/{sub}" if sub else f"~/{root}",
            open=True,
            href=href,
        )
        for (root, sub), rows in sorted(
            groups.items(), key=lambda kv: -max(i["mtime"] for i in kv[1])
        )
    )
    count = "1 to review" if len(items) == 1 else f"{len(items)} to review"
    return (
        f'<details class="root" id="inbox" data-pin="1" data-key="root:inbox"'
        f' data-name="inbox" data-newest="{int(max(i["mtime"] for i in items))}"'
        f' data-open="1" open>'
        f'<summary>inbox <span class="count">{count}</span></summary>'
        f'<div class="rbody">{cards}</div></details>'
    )


def tomb_item(entry: dict) -> dict | None:
    """Turn a state tombstone into a renderable item under its current root."""
    path = Path(entry["path"])
    found = root_of(path)
    if found is None:
        return None  # moved outside every scanned root; nothing to group it under
    label, root = found
    return {
        **entry,
        "path": path,
        "project": label,
        "rel": str(path.relative_to(root)),
        "kind": "artifact",
        "mtime": 0.0,
        "broken": 0,
        "missing": [],
    }


def build_html(
    items: list[dict],
    tombstones: list[dict],
    archived: tuple = (),
    href: Href = as_href,
    title: str = "atlas",
    summary: str = "",
    generated: str = "",
) -> str:
    generated = generated or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    n_art = sum(1 for i in items if i["kind"] == "artifact")
    n_doc = len(items) - n_art
    projects: dict[str, list[dict]] = {}
    for item in items:
        projects.setdefault(item["project"], []).append(item)
    # Roots are always alphabetical; only the content inside them re-sorts.
    ordered = sorted(projects.items(), key=lambda kv: kv[0].lower())
    tombs = [t for t in (tomb_item(e) for e in tombstones) if t]
    tombs.sort(key=lambda t: t.get("removed_on") or "", reverse=True)
    tomb_roots: dict[str, list[dict]] = {}
    for item in tombs:
        tomb_roots.setdefault(item["project"], []).append(item)

    # The inbox is the first child of #groups so filter/sort/flat mode apply to it.
    review = inbox_items(items)
    inbox = inbox_html(review, href)
    sections = inbox + "".join(root_html(name, rows, href=href) for name, rows in ordered)
    review_meta = f" · {len(review)} to review" if review else ""
    empty = (
        '<p id="empty">No artifacts yet — nothing indexed under the scanned roots.</p>'
        if not items
        else ""
    )
    roots = " · ".join(f"~/{name}" for name, _ in ROOTS)
    # A separate section, after #artifacts: the client-side JS never touches it.
    archive_buckets: dict[str, list[dict]] = {}
    for entry in archived:
        archive_buckets.setdefault(str(entry.get("bucket", "")), []).append(entry)
    archive_rows = "".join(
        f'<tr><td><a href="{esc(href(ARCHIVE / bucket))}">{esc(bucket)}</a></td>'
        f"<td>{len(entries)}</td>"
        f"<td>{human_size(sum(int(e.get('size', 0)) for e in entries))}</td></tr>"
        for bucket, entries in sorted(archive_buckets.items(), reverse=True)
    )
    archive_section = (
        '<section id="archive">'
        '<h2 id="archive-heading">archive</h2>'
        f'<details data-key="archive"><summary>Archive ({len(archived)} files · '
        f"{human_size(sum(int(e.get('size', 0)) for e in archived))})</summary>"
        '<table class="t"><thead><tr><th>bucket</th><th>files</th><th>size</th>'
        f"</tr></thead><tbody>{archive_rows}</tbody></table></details></section>"
        if archived
        else ""
    )
    archive_meta = f" · {len(archived)} archived" if archived else ""
    summary_line = f'<p class="meta">{esc(summary)}</p>\n' if summary else ""
    # Collapsed by default and absent entirely while there is nothing removed.
    removed_section = (
        '<section id="removed">'
        '<h2 id="removed-heading">removed</h2>'
        f'<details data-key="removed"><summary>Removed ({len(tombs)})</summary>'
        + "".join(
            root_html(name, rows, when="removed", prefix="removed:", href=href)
            for name, rows in sorted(tomb_roots.items(), key=lambda kv: kv[0].lower())
        )
        + "</details></section>"
        if tombs
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)}</title>
<link rel="icon" href="{FAVICON}">
<style>{CSS}</style>
</head>
<body>
<header>
<h1 id="atlas">{esc(title)}</h1>
<p class="meta">Generated {generated} · {n_art} artifacts · {n_doc} docs{review_meta} · {len(tombstones)} removed{archive_meta}</p>
<p class="meta">Roots: {esc(roots)}</p>
{summary_line}</header>
<section id="artifacts">
<h2 id="artifacts-heading">artifacts</h2>
<div class="controls">
<input id="q" type="search" placeholder="filter by title, path or summary" autocomplete="off" spellcheck="false">
<select id="sort" aria-label="sort">
<option value="newest">newest first · within roots</option>
<option value="name">A–Z · within roots</option>
<option value="newest-flat">newest first · all files</option>
<option value="name-flat">A–Z · all files</option>
</select>
</div>
<p id="none" hidden>no matches</p>
{empty}
<div id="groups">
{sections}
</div>
<div id="flat" hidden><table class="t"><thead><tr><th>artifact</th><th>modified</th><th>summary</th></tr></thead><tbody></tbody></table></div>
</section>
{archive_section}
{removed_section}
<script>{JS}</script>
</body>
</html>
"""


# --- self-test ---------------------------------------------------------------


def self_test() -> None:
    global ARCHIVE  # the flat-layout check points the archive at a temp dir
    global ROOTS, WALK_TIMEOUT, walk_root  # the scan checks fake these three
    global HOME  # the send checks stage files under a throwaway home
    global RENDER_VERSION  # the digest check bumps the renderer
    fm = "---\ntitle: x\n---\n\n# Real Title\n\nBody text here.\n"
    assert strip_front_matter(fm).lstrip().startswith("# Real Title")
    assert markdown_title(fm, "stem") == "Real Title"
    assert markdown_summary(fm) == "Body text here."
    assert markdown_title("no heading\n", "stem") == "stem"

    md = (
        "# T\n\n[![ci](b.svg)](https://x)\n\n- item\n\n| a | b |\n\n```\ncode\n```\n\n"
        'Some **bold** `code` and [link](https://y).\n'
    )
    assert markdown_summary(md) == "Some bold code and link."
    assert markdown_summary("# only a heading\n") == ""

    doc = (
        '<html><head><title>Doc &amp; One</title><style>p{color:red}</style></head>'
        "<body><h1>H</h1><p>Hello <b>world</b>.</p></body></html>"
    )
    assert html_title(doc, "s") == "Doc & One"
    assert html_summary(doc) == "Hello world."
    plain = "<html><body><h1>Only H1</h1>Text after.</body></html>"
    assert html_title(plain, "stem") == "Only H1"
    assert html_summary(plain) == "Text after."
    assert html_title("<html></html>", "stem") == "stem"

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        (base / "a.md").write_text("x", encoding="utf-8")
        (base / "b.md").write_text("x", encoding="utf-8")
        links = extract_links(
            '[a](b.md#top) [c](https://x/y.md) [d](e) <a href="f.html">g</a> [i](sub/x.htm)',
            True,
        )
        assert links == ["b.md", "f.html", "sub/x.htm"], links
        assert extract_links('<a href="q.md?x=1">q</a>', False) == ["q.md"]
        count, missing = check_links(
            base / "a.md", "[a](b.md) [b](https://x/y.md) [c](nope.md#z)", True
        )
        assert (count, missing) == (1, ["nope.md"]), (count, missing)

    assert classify(Path("/r/README.md")) == "doc"
    assert classify(Path("/r/x/readme.MD")) == "doc"
    assert classify(Path("/r/.github/ISSUE/x.md")) == "doc"
    assert classify(Path("/r/a/b.html")) == "artifact"

    assert esc('a & <b> "c"') == "a &amp; &lt;b&gt; &quot;c&quot;"
    assert len(truncate("word " * 100)) <= 180
    assert truncate("word " * 100).endswith("…")
    assert truncate("aa bb cc", 5) == "aa…"

    assert 'id="removed"' not in build_html([], [])

    # Review marker: leading front matter only, any truthy spelling.
    assert has_marker("---\nreview: true\n---\n# T\n", True)
    assert has_marker("---\nReview: YES\n---\n", True)
    assert has_marker('---\nreview: "1"\n---\n', True)
    assert not has_marker("# T\n\nreview: true\n", True)  # outside front matter
    assert not has_marker("---\ntitle: x\n---\n\nreview: true\n", True)
    assert not has_marker("---\nreview: false\n---\n", True)
    assert not has_marker("---\nreview: true\n# no closing delimiter\n", True)
    assert has_marker('<meta name="atlas-review" content="1">', False)
    assert has_marker("<META CONTENT=1 NAME='Atlas-Review'>", False)
    assert not has_marker('<meta name="viewport" content="1">', False)

    assert strip_marker("---\nreview: true\ntitle: t\n---\n\n# H\n", True) == (
        "---\ntitle: t\n---\n\n# H\n"
    )
    assert strip_marker("---\nreview: true\n---\n\n# H\n", True) == "# H\n"
    assert strip_marker("# H\n\nreview: true\n", True) == "# H\n\nreview: true\n"
    assert strip_marker('<p>a</p>\n<meta name="atlas-review" content="1">\n', False) == (
        "<p>a</p>\n"
    )
    assert strip_marker('<head><meta name="atlas-review" content="1"></head>', False) == (
        "<head></head>"
    )

    def art(root: str, rel: str, mtime: float = 1000.0, **extra) -> dict:
        return {
            "path": HOME / root / rel, "project": root, "rel": rel,
            "title": rel, "summary": "", "mtime": mtime, "kind": "artifact",
            "broken": 0, "missing": [], "marked": False, **extra,
        }

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        md = base / "m.md"
        md.write_text("---\nreview: true\ntitle: t\n---\n\n# H\n", encoding="utf-8")
        strip_marker_file(md)
        assert md.read_text(encoding="utf-8") == "---\ntitle: t\n---\n\n# H\n"
        md.write_text("---\nreview: true\n---\n\n# H\n", encoding="utf-8")
        strip_marker_file(md)
        assert md.read_text(encoding="utf-8") == "# H\n"
        page = base / "p.html"
        page.write_text('<p>a</p>\n<meta name="atlas-review" content="1">\n', encoding="utf-8")
        strip_marker_file(page)
        assert page.read_text(encoding="utf-8") == "<p>a</p>\n"

    page = build_html([art("dev", "p/x.md")], [])
    assert 'id="inbox"' not in page  # unmarked files never queue
    assert "to review" not in page  # nor add a header count
    page = build_html([art("dev", "p/x.md", marked=True)], [])
    assert page.index('id="inbox"') < page.index('data-name="dev"')
    assert "~/dev/p <span" in page and ">inbox <span" in page  # card label and summary
    assert 'id="inbox"' not in build_html([art("dev", "p/x.md", mtime=9999.0)], [])  # edits don't queue
    assert "1 to review" in build_html([art("dev", "p/x.md", marked=True)], [])
    assert "2 to review" in build_html(
        [art("dev", "p/x.md", marked=True), art("dev", "q.md", marked=True)], []
    )
    page = build_html([art("dev", "p/x.md", marked=True)], [])
    assert 'data-name="~/dev/p" data-newest="1000"' in page  # inbox card carries the label
    assert proj_html("dev", "", [art("dev", "p/x.md")], label="~/dev/x").count("~/dev/x") >= 2

    page = wrap_preview("<p>hi</p>", Path("/tmp/note.md"))
    assert "<p>hi</p>" in page  # body kept verbatim as HTML
    assert "file:///tmp/note.md" in page  # footer links back to the source
    assert page.startswith("<!DOCTYPE html>")

    # Previews carry GitHub's heading anchors, so #fragments in links land.
    page = wrap_preview("<h2>3. Wire protocol</h2>", Path("/tmp/note.md"))
    assert '<h2 id="3-wire-protocol">3. Wire protocol</h2>' in page, page
    slugged = heading_ids(
        "<h2>The <code>palette.toml</code> [providers] table</h2>"
        "<h3>Notes</h3><h3>Notes</h3><h4>Ünïcode — ok</h4>"
    )
    assert 'id="the-palettetoml-providers-table"' in slugged, slugged
    assert "<code>palette.toml</code>" in slugged, slugged  # inner markup kept
    assert 'id="notes"' in slugged and 'id="notes-1"' in slugged, slugged
    assert 'id="ünïcode-ok"' in slugged, slugged

    page = build_html([art("dev", "p/x.md", marked=True)], [])
    assert 'data-title="p/x.md" data-mtime="1000"' in page  # sort keys present
    assert '<link rel="icon" href="data:image/svg+xml,' in page  # inline favicon
    assert 'data-name="p" data-newest="1000"' in page
    assert '<details class="root"' in page
    assert '<details class="root" open' not in page  # collapsed by default
    assert '<details class="project" open' not in page
    # Only the inbox root and its cards default open; that is two data-open marks.
    assert page.count('data-open="1"') == 2, page.count('data-open="1"')
    assert (
        '<details class="root" id="inbox" data-pin="1" data-key="root:inbox"'
        ' data-name="inbox" data-newest="1000" data-open="1" open>' in page
    )
    assert (
        '<details class="project" data-key="inbox:dev/p" data-name="~/dev/p"'
        ' data-newest="1000" data-open="1" open>' in page
    )
    page = build_html([art("dev", "p/x.md")], [])
    assert 'data-open="1"' not in page  # empty inbox: nothing opens by default
    for mode in ("newest", "name", "newest-flat", "name-flat"):
        assert f'<option value="{mode}">' in page

    # Roots stay alphabetical; a root's own top-level group always leads it.
    page = build_html([art("learning", "a.md", 9000.0), art("dev", "p/x.md")], [])
    assert page.index('data-name="dev"') < page.index('data-name="learning"')
    page = build_html([art("dev", "z.md", 100.0), art("dev", "p/z.md", 9000.0)], [])
    assert page.index('data-top="1"') < page.index('data-name="p"')

    tomb = {
        "path": str(HOME / "dev" / "p" / "gone.md"), "title": "Gone",
        "summary": "old", "removed_on": "2026-01-01",
    }
    page = build_html([], [tomb])
    assert 'id="removed"' in page
    assert '<details data-key="removed">' in page  # collapsed, never auto-opened
    assert 'data-key="removed:dev/p"' in page  # grouped under its root + project
    assert "<s>Gone</s>" in page and "<th>removed</th>" in page

    # A file that comes back stops being a tombstone instead of showing twice.
    merged, tombs = reconcile(
        [art("dev", "p/gone.md")], {tomb["path"]: {**tomb, "kind": "artifact"}}
    )
    assert merged[tomb["path"]]["removed_on"] is None and tombs == []

    # A skipped root keeps its entries: a wedged walk is not a deletion.
    gone = {"title": "Gone", "summary": "", "removed_on": None}
    merged, tombs = reconcile([], {"/h/dev/gone.md": gone}, skipped=[Path("/h/dev")])
    assert merged["/h/dev/gone.md"]["removed_on"] is None and tombs == []

    # Same under a root that really exists, so the live-root guard cannot be why.
    with tempfile.TemporaryDirectory() as tmp:
        saved, ROOTS = ROOTS, (("t", Path(tmp)),)
        try:
            key = str(Path(tmp) / "gone.md")
            merged, tombs = reconcile([], {key: gone}, skipped=[Path(tmp)])
            assert merged[key]["removed_on"] is None and tombs == []
            assert len(reconcile([], {key: gone})[1]) == 1  # unskipped: tombstones
        finally:
            ROOTS = saved

    # A root still walking at the deadline is skipped; the rest still return.
    with tempfile.TemporaryDirectory() as tmp:
        slow, fast = Path(tmp) / "slow", Path(tmp) / "fast"
        slow.mkdir()
        fast.mkdir()
        fake = [("fast", fast / "a.md"), ("fast", fast / "b.md")]

        def fake_walk(label: str, _root: Path) -> list[tuple[str, Path]]:
            if label == "slow":
                time.sleep(5)
                return []
            return fake

        real_walk, real_timeout = walk_root, WALK_TIMEOUT
        err = io.StringIO()
        start = time.monotonic()
        try:
            WALK_TIMEOUT, walk_root = 0.2, fake_walk
            with contextlib.redirect_stderr(err):
                found, skipped = iter_files([("slow", slow), ("fast", fast)])
            elapsed = time.monotonic() - start
        finally:
            WALK_TIMEOUT, walk_root = real_timeout, real_walk
        assert skipped == [slow], skipped
        assert found == fake, found
        assert elapsed < 2, elapsed
        assert "still walking after 0.2s" in err.getvalue(), err.getvalue()

    # Theme injection: add once, refresh in place, refuse a page with no <head>.
    page = "<html><head><title>x</title></head><body></body></html>"
    once = theme_html(page)
    assert once is not None and once.count("data-atlas-theme") == 1
    assert once.index("data-atlas-theme") < once.index("</head>")
    assert theme_html(once) == once  # idempotent
    stale = once.replace("--bg:#0f1113", "--bg:#fff")
    refreshed = theme_html(stale)
    assert refreshed is not None and refreshed.count("data-atlas-theme") == 1
    assert "--bg:#0f1113" in refreshed and "--bg:#fff" not in refreshed
    assert theme_html("<html><body>x</body></html>") is None

    # Mobile: long tokens wrap, and the index stacks rows below 480px.
    assert "code,th,td{overflow-wrap:anywhere}" in THEME
    assert "p,li,blockquote,summary,h1,h2,h3,h4{overflow-wrap:break-word}" in THEME
    assert "@media (max-width:600px){body{padding:20px 14px 48px}}" in THEME
    assert "@media (max-width:480px){" in CSS
    assert "table.t thead{display:none}" in CSS
    assert "#q{flex:1 1 100%}" in CSS

    # Viewport: added when missing, before the theme block, never duplicated.
    for _ in range(2):
        page = theme_html(page)
    assert len(VIEWPORT_RE.findall(page)) == 1, page
    assert page.index(VIEWPORT_META) < page.index("data-atlas-theme")
    assert len(THEME_RE.findall(page)) == 1, page
    assert page.count("<!-- prettier-ignore -->") == 1, page
    for meta in (
        '<meta name="viewport" content="width=device-width">',
        "<meta name='viewport' content='width=device-width'>",
    ):
        doc = f"<html><head>{meta}<title>x</title></head><body></body></html>"
        for _ in range(2):
            doc = theme_html(doc)
        assert len(VIEWPORT_RE.findall(doc)) == 1, doc
        assert doc.count("viewport") == 1, doc
        assert doc.count("<!-- prettier-ignore -->") == 1, doc

    # Preview cache invalidates on a stylesheet or renderer change, not on the file alone.
    md_path = Path(tempfile.gettempdir()) / "atlas-preview.md"
    stable = preview_digest(md_path, "text")
    assert stable == preview_digest(md_path, "text")
    assert stable != preview_digest(md_path, "text", css="x")
    saved_render = RENDER_VERSION
    try:
        RENDER_VERSION = saved_render + 1
        assert preview_digest(md_path, "text") != stable
    finally:
        RENDER_VERSION = saved_render
    assert preview_digest(md_path, "text") == stable

    # Archive: calendar-aware ages, buckets, ticket ids and section rendering.
    ref = date(2026, 5, 17)
    assert parse_age("6m", ref) == date(2025, 11, 17)
    assert parse_age("6m", date(2026, 5, 31)) == date(2025, 11, 30)  # day clamps
    assert parse_age("2w", ref) == date(2026, 5, 3)
    assert parse_age("30d", ref) == date(2026, 4, 17)
    assert parse_age("2026-01-01", ref) == date(2026, 1, 1)
    try:
        parse_age("soon", ref)
        raise AssertionError("parse_age accepted a bad value")
    except ValueError:
        pass
    assert bucket_for(date(2026, 5, 17)) == "2026-Q2"
    assert bucket_for(date(2026, 5, 17), "month") == "2026-05"
    assert bucket_for(date(2026, 5, 17), "week") == "2026-W20"
    assert bucket_for(date(2026, 1, 1)) == "2026-Q1"
    assert story_of(Path("/x/PER-1234/docs/plan.md")) == "PER-1234"
    assert story_of(Path("/x/docs/plan.md")) is None

    # Story detection: front matter beats the path, then a meta tag, then the path.
    assert story_from_text('---\nstory: "per-1234"\n---\n# T\n', True) == "PER-1234"
    assert story_from_text("---\nTicket: PER-7\n---\n", True) == "PER-7"
    assert story_from_text("---\nstory: PER-1 PER-2\n---\n", True) is None  # multi-value
    assert story_from_text("# T\n\nstory: PER-1\n", True) is None  # outside front matter
    assert story_from_text('<meta name="atlas-story" content="per-42">', False) == "PER-42"
    assert story_from_text("<META CONTENT='PER-8' NAME=atlas-story>", False) == "PER-8"
    assert story_from_text('<meta name="atlas-story" content="PER-1 PER-2">', False) is None
    assert detect_story(Path("/x/ZZ-9/n.md"), "---\nstory: PER-1234\n---\n", True) == "PER-1234"
    assert detect_story(Path("/x/QQ-9/n.md"), "---\nstory: nope\n---\n", True) == "QQ-9"
    assert detect_story(Path("/x/PER-1234/docs/plan.md"), "plain", True) == "PER-1234"
    assert detect_story(Path("/x/docs/plan.md"), "plain", True) is None
    assert "atlas archive --story" in HELP and "review: true" in HELP  # agent contract

    with tempfile.TemporaryDirectory() as tmp:
        saved, ARCHIVE = ARCHIVE, Path(tmp)
        try:
            flat = dest_for("stories/PER-1", HOME / "dev" / "p" / "x.md")
            assert flat == ARCHIVE / "stories" / "PER-1" / "x.md"
            flat.parent.mkdir(parents=True)
            flat.write_text("x", encoding="utf-8")
            assert unique_dest(flat).name == "x-1.md"
            assert dest_for("2026-Q2", HOME / "dev" / "p" / "x.md") == (
                ARCHIVE / "2026-Q2" / "dev" / "p" / "x.md"
            )
        finally:
            ARCHIVE = saved

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        repo = base / "repo"
        (repo / ".git").mkdir(parents=True)
        (repo / "child.md").write_text("x", encoding="utf-8")
        (base / "outside.md").write_text("x", encoding="utf-8")
        assert in_repo(repo / "child.md")
        assert not in_repo(base / "outside.md")
        dest = base / "plan.html"
        dest.write_text("x", encoding="utf-8")
        assert unique_dest(dest) == base / "plan-1.html"
        (base / "plan-1.html").write_text("x", encoding="utf-8")
        assert unique_dest(dest) == base / "plan-2.html"

    assert human_size(812) == "812 B"
    assert human_size(2048) == "2 KB"
    assert human_size(12.4 * 1024) == "12.4 KB"

    arch = {
        "path": str(HOME / "dev" / "p" / "x.md"),
        "dest": str(ARCHIVE / "2026-Q2" / "dev" / "p" / "x.md"),
        "bucket": "2026-Q2", "archived_on": "2026-05-17", "size": 812,
    }
    page = build_html([art("dev", "p/x.md")], [tomb], [arch])
    assert 'id="archive"' in page and 'data-key="archive"' in page
    assert (ARCHIVE / "2026-Q2").as_uri() in page
    assert "1 archived" in page
    assert page.index('id="artifacts"') < page.index('id="archive"') < page.index('id="removed"')
    assert 'id="archive"' not in build_html([art("dev", "p/x.md")], [])

    # CLI: --story ignores age, rejects a bad id, and --list puts stories last.
    script = Path(__file__).resolve()
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        (home / "dev" / "p").mkdir(parents=True)
        (home / "dev" / "p" / "fresh.md").write_text(
            "---\nstory: PER-1234\n---\n# F\n", encoding="utf-8"
        )
        env = {**os.environ, "HOME": str(home)}

        def run(*args: str) -> subprocess.CompletedProcess:
            return subprocess.run(
                [sys.executable, str(script), "archive", *args],
                env=env, capture_output=True, text=True, timeout=120, check=False,
            )

        done = run("--story", "PER-1234")
        assert done.returncode == 0, done.stderr
        assert "1 file for PER-1234 -> ~/archive (dry run" in done.stdout, done.stdout
        assert "stories/PER-1234" in done.stdout
        assert (home / "dev" / "p" / "fresh.md").exists()  # a fresh file stays put

        bad = run("--story", "PER")
        assert bad.returncode == 2 and "atlas: bad story: PER" in bad.stderr, bad.stderr

        (home / ".config" / "atlas").mkdir(parents=True)
        (home / ".config" / "atlas" / "archive.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "items": [
                        {"path": "/a", "dest": "/a", "bucket": "stories/AA-1",
                         "archived_on": "2026-02-01", "size": 1},
                        {"path": "/b", "dest": "/b", "bucket": "2026-Q2",
                         "archived_on": "2026-01-01", "size": 1},
                        {"path": "/c", "dest": "/c", "bucket": "stories/ZZ-9",
                         "archived_on": "2026-03-01", "size": 1},
                    ],
                }
            ),
            encoding="utf-8",
        )
        listed = run("--list")
        assert listed.returncode == 0, listed.stderr
        lines = listed.stdout.splitlines()
        assert lines[1].startswith("2026-Q2"), lines
        assert lines[2].startswith("stories/ZZ-9"), lines
        assert lines[3].startswith("stories/AA-1"), lines

    # Send: the index keeps file:// links; a staged page only has page-relative ones.
    page = build_html([art("dev", "p/x.md")], [])
    assert (HOME / "dev" / "p" / "x.md").as_uri() in page
    staged = build_html([art("dev", "p/x.md", marked=True)], [], href=tree_hrefs([]))
    assert 'href="dev/p/x.md"' in staged and "file://" not in staged, staged
    assert "_preview/" not in staged

    # Selection: the inbox by default, explicit paths by request, a bad path refused.
    with tempfile.TemporaryDirectory() as tmp:
        root = (Path(tmp) / "dev").resolve()
        (root / "p").mkdir(parents=True)
        marked = root / "p" / "plan.md"
        marked.write_text("---\nreview: true\n---\n# Plan\n", encoding="utf-8")
        plain = root / "p" / "page.html"
        plain.write_text("<p>n</p>", encoding="utf-8")
        saved, ROOTS = ROOTS, (("dev", root),)
        try:
            items = [scan_one(("dev", p), {"dev": root}) for p in (marked, plain)]
            chosen, code = select_for_send(items, [])
            assert code == 0 and [i["path"] for i in chosen] == [marked], chosen
            chosen, code = select_for_send(items, [str(plain)])  # marker bypassed
            assert code == 0 and [i["path"] for i in chosen] == [plain], chosen
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                chosen, code = select_for_send(items, [str(root / "nope.md")])
            assert chosen is None and code == 1, (chosen, code)
            assert "no such file" in err.getvalue(), err.getvalue()
        finally:
            ROOTS = saved

    # Staging: index at the root, artifacts by home-relative path, previews under _preview/.
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp).resolve()
        home, out = base / "home", base / "stage"
        md = home / "dev" / "p" / "PLAN.md"
        md.parent.mkdir(parents=True)
        md.write_text("---\nreview: true\n---\n# Plan\n", encoding="utf-8")
        html_file = home / "learning" / "q" / "page.html"
        html_file.parent.mkdir(parents=True)
        html_file.write_text(
            '<meta name="atlas-review" content="1"><p>x</p>', encoding="utf-8"
        )
        preview = base / "abc123.html"
        preview.write_text(f'<a href="{md.as_uri()}">src</a>', encoding="utf-8")
        saved_home = HOME
        try:
            HOME = home
            pinned = art("dev", "p/PLAN.md", marked=True)
            pinned["preview"] = preview
            stage_tree([pinned, art("learning", "q/page.html", marked=True)], out)
        finally:
            HOME = saved_home
        files = sorted(
            p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()
        )
        assert files == [
            "_preview/abc123.html",
            "dev/p/PLAN.md",
            "index.html",
            "learning/q/page.html",
        ], files
        staged = (out / "index.html").read_text(encoding="utf-8")
        assert 'href="dev/p/PLAN.md"' in staged, staged
        assert 'href="_preview/abc123.html"' in staged
        assert "file://" not in staged
        assert "sent for review" in staged
        link = (out / "_preview" / "abc123.html").read_text(encoding="utf-8")
        assert "../dev/p/PLAN.md" in link, link  # a preview still reaches its source

    # Linked files: what an artifact points at comes along, a few levels deep.
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp).resolve()
        home = base / "home"
        dev = home / "dev" / "p"
        dev.mkdir(parents=True)
        (dev / "doc.html").write_text(
            '<a href="arch.md">a</a> <img src="pic%20one.png">'
            ' <a href="https://x.test/y.md">e</a> <a href="#top">t</a>'
            ' <a href="/etc/hosts">abs</a> <a href="gone.md">g</a>'
            ' <a href="../../../outside.md">o</a> <a href="../sibling.md">s</a>'
            ' <a href="node_modules/x.md">n</a> <a href="sub/">d</a>',
            encoding="utf-8",
        )
        (dev / "arch.md").write_text("[b](deep2.md)\n", encoding="utf-8")
        (dev / "deep2.md").write_text("[c](deep3.md)\n", encoding="utf-8")
        (dev / "deep3.md").write_text("[d](deep4.md)\n", encoding="utf-8")
        (dev / "deep4.md").write_text("# too deep\n", encoding="utf-8")
        (dev / "pic one.png").write_bytes(b"png")
        (home / "dev" / "sibling.md").write_text("x", encoding="utf-8")
        (base / "outside.md").write_text("x", encoding="utf-8")  # one level above $HOME
        (dev / "node_modules").mkdir()
        (dev / "node_modules" / "x.md").write_text("x", encoding="utf-8")
        (dev / "sub").mkdir()
        (dev / "sub" / "index.html").write_text("<p>i</p>", encoding="utf-8")
        saved_home = HOME
        try:
            HOME = home
            got = collect_linked(dev / "doc.html")
        finally:
            HOME = saved_home
        assert got == {
            dev / "arch.md",
            dev / "deep2.md",
            dev / "deep3.md",
            dev / "pic one.png",
            home / "dev" / "sibling.md",
            dev / "sub" / "index.html",
        }, got
        # The cap holds even when one page links more than it.
        many = home / "many"
        many.mkdir()
        targets = []
        for n in range(LINK_CAP + 50):
            (many / f"f{n}.md").write_text("x", encoding="utf-8")
            targets.append(f'<a href="f{n}.md">f</a>')
        (many / "hub.html").write_text("\n".join(targets), encoding="utf-8")
        try:
            HOME = home
            capped = collect_linked(many / "hub.html")
        finally:
            HOME = saved_home
        assert len(capped) == LINK_CAP, len(capped)
        assert linked_note(set()) == ""
        assert linked_note({dev / "a.md"}) == " (+1 linked file)"
        assert linked_note({dev / "a.md", dev / "b.md"}) == " (+2 linked files)"

    # Staging: linked files land at their home-relative path; a preview's own
    # relative links are rebased, so they resolve from _preview/.
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp).resolve()
        home, out = base / "home", base / "stage"
        page = home / "dev" / "q" / "page.html"
        page.parent.mkdir(parents=True)
        page.write_text('<a href="notes.md">n</a>', encoding="utf-8")
        (page.parent / "notes.md").write_text("# N\n", encoding="utf-8")
        preview = base / "prev.html"
        preview.write_text(
            '<a href="notes.md">n</a> <a href="#top">t</a>'
            ' <a href="https://x.test">x</a>',
            encoding="utf-8",
        )
        saved_home = HOME
        try:
            HOME = home
            item = art("dev", "q/page.html", marked=True)
            item["preview"] = preview
            linked = stage_tree([item], out)
        finally:
            HOME = saved_home
        assert linked == {page.parent / "notes.md"}, linked
        assert (out / "dev" / "q" / "notes.md").is_file()
        staged_preview = (out / "_preview" / "prev.html").read_text(encoding="utf-8")
        assert 'href="../dev/q/notes.md"' in staged_preview, staged_preview
        assert 'href="#top"' in staged_preview and 'href="https://x.test"' in (
            staged_preview
        )

    # Rendered Markdown: a linked .md goes out rendered under _preview/, and every
    # staged HTML file points at that copy while the raw source stays put.
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp).resolve()
        home, out = base / "home", base / "stage"
        page = home / "dev" / "q" / "page.html"
        page.parent.mkdir(parents=True)
        page.write_text(
            '<a href="notes.md#top">n</a> <a href="notes.md?x=1">q</a>'
            ' <a href="gone.md">g</a> <a href="https://x.test/y.md">e</a>'
            ' <a href="//cdn.test/z.md">p</a> <a href="/etc/hosts">a</a>',
            encoding="utf-8",
        )
        notes = page.parent / "notes.md"
        notes.write_text("# N\n", encoding="utf-8")
        preview = base / "prev.html"
        preview.write_text('<a href="notes.md#top">n</a>', encoding="utf-8")
        rendered = base / "rendered.html"
        rendered.write_text("<p>n</p>", encoding="utf-8")
        saved_home = HOME
        try:
            HOME = home
            item = art("dev", "q/page.html", marked=True)
            item["preview"] = preview
            stage_tree([item], out, {notes: rendered})
            stage_tree([art("dev", "q/page.html", marked=True)], base / "bare")
        finally:
            HOME = saved_home
        staged = (out / "dev" / "q" / "page.html").read_text(encoding="utf-8")
        assert 'href="../../_preview/rendered.html#top"' in staged, staged
        assert 'href="../../_preview/rendered.html?x=1"' in staged, staged
        assert 'href="gone.md"' in staged, staged  # never collected, left alone
        assert 'href="https://x.test/y.md"' in staged, staged
        assert 'href="//cdn.test/z.md"' in staged and 'href="/etc/hosts"' in staged
        staged_preview = (out / "_preview" / "prev.html").read_text(encoding="utf-8")
        assert 'href="rendered.html#top"' in staged_preview, staged_preview
        assert (out / "dev" / "q" / "notes.md").is_file()  # the source still ships
        assert (out / "_preview" / "rendered.html").is_file()
        bare = (base / "bare" / "dev" / "q" / "page.html").read_text(encoding="utf-8")
        assert 'href="notes.md#top"' in bare, bare  # unrendered: link stays

    # Config: named targets, branch defaults to main, several targets need --to.
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "config.json"
        cfg.write_text(
            json.dumps({"send": {"targets": {"review": {"repo": "git@h:o/r.git"}}}}),
            encoding="utf-8",
        )
        targets = send_config(cfg)
        assert targets == {"review": {"repo": "git@h:o/r.git", "branch": "main"}}, (
            targets
        )
        assert pick_target(targets, None) == ("review", 0)
        assert send_config(Path(tmp) / "absent.json") is None
        cfg.write_text(
            json.dumps(
                {
                    "send": {
                        "targets": {
                            "a": {"repo": "r1", "branch": "dev"},
                            "b": {"repo": "r2"},
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        targets = send_config(cfg)
        assert targets is not None and targets["a"]["branch"] == "dev", targets
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            assert pick_target(targets, None) == (None, 2)
        assert "--to is required: a, b" in err.getvalue(), err.getvalue()
        with contextlib.redirect_stderr(io.StringIO()):
            assert pick_target(targets, "nope") == (None, 2)
        cfg.write_text(json.dumps({"send": {"targets": {"a": {}}}}), encoding="utf-8")
        try:
            send_config(cfg)
            raise AssertionError("send_config accepted a target with no repo")
        except SendError as err:
            assert 'needs a "repo"' in str(err), err
        cfg.write_text("{", encoding="utf-8")
        try:
            send_config(cfg)
            raise AssertionError("send_config accepted broken JSON")
        except SendError:
            pass

    # Notify: config parsing, the payload ntfy receives, and the push-only rule.
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "config.json"
        good = {
            "send": {
                "targets": {"review": {"repo": "git@h:o/r.git"}},
                "notify": {
                    "url": "https://n.example/",
                    "topic": "atlas-review",
                    "site": "https://atlas.example",
                    "token": "",
                },
            }
        }
        cfg.write_text(json.dumps(good), encoding="utf-8")
        notify = notify_config(cfg)
        assert notify == {
            "url": "https://n.example/",
            "topic": "atlas-review",
            "site": "https://atlas.example",
            "token": "",
        }, notify
        cfg.write_text(
            json.dumps(
                {
                    "send": {
                        "targets": {"review": {"repo": "r"}},
                        "notify": {"url": "https://n.example", "topic": "t"},
                    }
                }
            ),
            encoding="utf-8",
        )
        assert notify_config(cfg) == {
            "url": "https://n.example",
            "topic": "t",
            "site": "",
            "token": "",
        }
        cfg.write_text(
            json.dumps({"send": {"targets": {"review": {"repo": "r"}}}}),
            encoding="utf-8",
        )
        assert notify_config(cfg) is None  # no notify key: stay quiet
        for bad in (
            {"topic": "t"},
            {"url": "https://n"},
            {"url": "n", "topic": ""},
            {"url": "n", "topic": "t", "token": 3},
            "oops",
        ):
            cfg.write_text(
                json.dumps(
                    {"send": {"targets": {"review": {"repo": "r"}}, "notify": bad}}
                ),
                encoding="utf-8",
            )
            try:
                notify_config(cfg)
                raise AssertionError(f"notify_config accepted {bad!r}")
            except SendError:
                pass

        sent: list = []

        def fake_opener(request, timeout=None):
            sent.append((request, timeout))
            return io.BytesIO(b"")

        def boom(request, timeout=None):
            raise AssertionError("notify ran when it should not have")

        rels = ["dev/x/PLAN.md", "learning/y/page.html"]
        assert notify_push(True, notify, rels, fake_opener) is True
        request, timeout = sent[-1]
        assert request.full_url == "https://n.example/atlas-review", request.full_url
        assert request.get_method() == "POST" and timeout == 10, (
            request.get_method(),
            timeout,
        )
        assert request.get_header("Title") == "atlas: 2 artifacts for review"
        assert request.get_header("Click") == "https://atlas.example"
        assert request.get_header("Tags") == "memo"
        assert request.get_header("Authorization") is None
        assert (
            request.data
            == b"2 artifacts sent for review: dev/x/PLAN.md, learning/y/page.html"
        )
        assert (
            notify_push(True, {**notify, "token": "k"}, ["dev/x.md"], fake_opener)
            is True
        )
        assert sent[-1][0].get_header("Authorization") == "Bearer k"
        assert sent[-1][0].get_header("Title") == "atlas: 1 artifact for review"
        assert sent[-1][0].data == b"1 artifact sent for review: dev/x.md"
        notify_push(True, {**notify, "site": ""}, ["a", "b", "c", "d"], fake_opener)
        assert sent[-1][0].data.endswith(b"a, b, c, +1 more"), sent[-1][0].data
        assert sent[-1][0].get_header("Click") is None
        # The order contract: no push, or no notify config, means no request.
        assert notify_push(False, notify, rels, boom) is False
        assert notify_push(True, None, rels, boom) is False
        assert notify_push(False, None, rels, boom) is False
        # A dead listener warns once and leaves the send a success.

        def broken(request, timeout=None):
            raise OSError("Connection refused")

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            assert notify_push(True, notify, rels, broken) is False
        assert "atlas: notify failed: Connection refused" in err.getvalue(), (
            err.getvalue()
        )
        with contextlib.redirect_stderr(io.StringIO()):
            assert post_notify(notify, "t", "b", broken) is False

    assert "send.notify" in HELP

    # An unconfigured send explains itself and never traces.
    with tempfile.TemporaryDirectory() as tmp:
        done = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "send"],
            env={**os.environ, "HOME": tmp},
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert done.returncode == 1, (done.returncode, done.stderr)
        assert "no send target configured" in done.stderr, done.stderr
        assert "Traceback" not in done.stderr
    assert "atlas send" in HELP


# --- dependencies and markdown previews --------------------------------------


def ensure_deps() -> bool:
    """Check the renderer atlas needs and install it when missing."""
    if shutil.which(CMARK):
        return True
    # A failed install must not rerun brew on every invocation.
    stamp = PREVIEW_DIR.parent / "cmark-missing"
    try:
        if time.time() - stamp.stat().st_mtime < 24 * 60 * 60:
            print(f"atlas: {CMARK} missing; retry paused (delete {home_rel(stamp)})", file=sys.stderr)
            return False
    except OSError:
        pass
    cmd = (
        ["brew", "install", CMARK]
        if sys.platform == "darwin"
        else ["sudo", "pacman", "-S", "--noconfirm", CMARK]
    )
    if not shutil.which(cmd[0]):
        print(f"atlas: {CMARK} missing and {cmd[0]} not found", file=sys.stderr)
        return False
    print(f"atlas: installing {CMARK} — {cmd[0]} {cmd[-1]}")
    env = dict(os.environ, HOMEBREW_NO_ENV_HINTS="1", HOMEBREW_NO_AUTO_UPDATE="1")
    try:
        subprocess.run(cmd, check=True, timeout=600, env=env)
    except (OSError, subprocess.SubprocessError) as err:
        print(f"atlas: install failed ({err}); run `{' '.join(cmd)}`", file=sys.stderr)
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.write_text("", encoding="utf-8")
        return False
    return shutil.which(CMARK) is not None


HEADING_RE = re.compile(r"(?is)<h([1-6])((?:\s[^>]*)?)>(.*?)</h\1\s*>")


def heading_slug(text: str) -> str:
    """The anchor GitHub gives a heading: lowercase words joined by hyphens.

    Punctuation goes, `-`/`_` stay, and a run of whitespace becomes one hyphen.
    """
    kept = "".join(
        ch for ch in text.lower() if ch.isalnum() or ch in "-_" or ch.isspace()
    )
    return "-".join(kept.split())


def heading_ids(body: str) -> str:
    """Add GitHub's anchor id to every heading, numbering repeats slug, slug-1."""
    seen: dict[str, int] = {}

    def repl(match: re.Match) -> str:
        level, attrs, inner = match.group(1), match.group(2), match.group(3)
        if re.search(r"(?i)\bid\s*=", attrs):
            return match.group(0)  # the author already chose an anchor
        base = heading_slug(html.unescape(re.sub(r"<[^>]+>", "", inner)))
        count = seen.get(base, 0)
        seen[base] = count + 1
        ident = base if count == 0 else f"{base}-{count}"
        return f'<h{level}{attrs} id="{ident}">{inner}</h{level}>'

    return HEADING_RE.sub(repl, body)


def wrap_preview(body: str, path: Path) -> str:
    body = heading_ids(body)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(path.name)}</title>
<style>{PREVIEW_CSS}</style>
</head>
<body>
<article>
{body}
</article>
<footer>rendered from <a href="{esc(path.as_uri())}">{esc(home_rel(path))}</a></footer>
</body>
</html>
"""


def preview_digest(path: Path, text: str, css: str = PREVIEW_CSS) -> str:
    """Cache key over the renderer and stylesheet too, so either change drops previews."""
    return hashlib.sha1(
        css.encode()
        + b"\0"
        + str(RENDER_VERSION).encode()
        + b"\0"
        + str(path).encode()
        + b"\0"
        + text.encode()
    ).hexdigest()[:16]


def render_preview(path: Path) -> Path | None:
    text = strip_front_matter(path.read_text(encoding="utf-8", errors="replace"))
    out = PREVIEW_DIR / f"{preview_digest(path, text)}.html"
    if out.exists():
        return out
    try:
        proc = subprocess.run(
            CMARK_ARGS,
            input=text,
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if proc.returncode != 0:
        return None
    PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
    out.write_text(wrap_preview(proc.stdout, path), encoding="utf-8")
    return out


def prune_previews(keep: set[Path]) -> None:
    if not PREVIEW_DIR.is_dir():
        return
    for stale in PREVIEW_DIR.glob("*.html"):
        if stale not in keep:
            stale.unlink(missing_ok=True)


# --- send --------------------------------------------------------------------

SEND_DIR = HOME / ".cache" / "atlas" / "send"
SEND_USAGE = "usage: atlas send [--to <name>] [path]..."
CONFIGURE_SEND = (
    'atlas: no send target configured; add {"send": {"targets": {"review": '
    '{"repo": "git@github.com:you/atlas-review.git"}}}} to '
)
FILE_URI_RE = re.compile(r"file://[^\"'<>\s]+")
NOTIFY_TIMEOUT = 10  # seconds; a push already landed, so never hang on the ping


class SendError(Exception):
    """A failure while sending; the message is readable and printed without a traceback."""


def send_block(path: Path = CONFIG) -> dict | None:
    """The `send` object from config.json, or None when the file has none."""
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as err:
        raise SendError(f"bad config {home_rel(path)}: {err}") from None
    if not isinstance(cfg, dict) or cfg.get("send") is None:
        return None
    block = cfg["send"]
    if not isinstance(block, dict):
        raise SendError(f'{home_rel(path)}: "send" must be an object')
    return block


def send_config(path: Path = CONFIG) -> dict[str, dict] | None:
    """`send.targets` from config.json as name -> {repo, branch}.

    None when nothing is configured, so the caller can explain how. A malformed
    block raises SendError: the user asked for this by name, so it must not fall
    back to defaults the way apply_config does for a malformed whole file.
    """
    block = send_block(path)
    if block is None:
        return None
    raw = block.get("targets")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise SendError(f'{home_rel(path)}: "send.targets" must be an object')
    targets: dict[str, dict] = {}
    for name, spec in raw.items():
        repo = spec.get("repo") if isinstance(spec, dict) else None
        if not isinstance(repo, str) or not repo:
            raise SendError(f'send target "{name}" needs a "repo"')
        branch = spec.get("branch", "main")
        if not isinstance(branch, str) or not branch:
            raise SendError(f'send target "{name}": "branch" must be a string')
        targets[name] = {"repo": repo, "branch": branch}
    return targets or None


def notify_config(path: Path = CONFIG) -> dict | None:
    """`send.notify` as {url, topic, site, token}, or None to stay quiet."""
    block = send_block(path)
    if block is None or block.get("notify") is None:
        return None
    raw = block["notify"]
    if not isinstance(raw, dict):
        raise SendError(f'{home_rel(path)}: "send.notify" must be an object')
    for key in ("url", "topic"):
        value = raw.get(key)
        if not isinstance(value, str) or not value:
            raise SendError(f'send notify needs a "{key}"')
    site, token = raw.get("site") or "", raw.get("token") or ""
    if not isinstance(site, str) or not isinstance(token, str):
        raise SendError('send notify: "site" and "token" must be strings')
    return {"url": raw["url"], "topic": raw["topic"], "site": site, "token": token}


def post_notify(
    cfg: dict, title: str, body: str, opener: Callable = urllib.request.urlopen
) -> bool:
    """POST one ntfy message; a failure warns and returns False, never raises."""
    headers = {
        "Title": title,
        "Tags": "memo",
        "Content-Type": "text/plain; charset=utf-8",
    }
    if cfg.get("site"):
        headers["Click"] = cfg["site"]
    if cfg.get("token"):
        headers["Authorization"] = f"Bearer {cfg['token']}"
    request = urllib.request.Request(
        f"{cfg['url'].rstrip('/')}/{cfg['topic']}",
        data=body.encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with opener(request, timeout=NOTIFY_TIMEOUT) as response:
            response.read()
    except (OSError, http.client.HTTPException) as err:
        print(f"atlas: notify failed: {err}", file=sys.stderr)
        return False
    return True


def notify_push(
    changed: bool,
    cfg: dict | None,
    rels: list[str],
    opener: Callable = urllib.request.urlopen,
) -> bool:
    """Wake the other machine, but only after a push that really changed something."""
    if not changed or cfg is None:
        return False
    count = len(rels)
    files = "artifact" if count == 1 else "artifacts"
    shown = ", ".join(rels[:3]) + (f", +{count - 3} more" if count > 3 else "")
    title = f"atlas: {count} {files} for review"
    return post_notify(cfg, title, f"{count} {files} sent for review: {shown}", opener)


def pick_target(targets: dict[str, dict], name: str | None) -> tuple[str | None, int]:
    """One configured target needs no --to; several do."""
    if name is None and len(targets) == 1:
        return next(iter(targets)), 0
    if name is None:
        print(f"atlas: --to is required: {', '.join(sorted(targets))}", file=sys.stderr)
        return None, 2
    if name not in targets:
        print(
            f"atlas: unknown send target: {name} (have: {', '.join(sorted(targets))})",
            file=sys.stderr,
        )
        return None, 2
    return name, 0


def select_for_send(
    items: list[dict], paths: list[str]
) -> tuple[list[dict] | None, int]:
    """Inbox items by default; explicit paths are sent whether marked or not."""
    if not paths:
        return inbox_items(items), 0
    targets, code = resolve_targets(paths)
    if targets is None:
        return None, code
    by_path = {item["path"]: item for item in items}
    chosen = []
    for path in targets:
        if path.suffix.lower() not in INDEX_EXTS:
            print(
                f"atlas: not a Markdown/HTML artifact: {home_rel(path)}",
                file=sys.stderr,
            )
            return None, 1
        item = by_path.get(path)
        if item is None:  # excluded from the index, or its root was skipped this run
            found = root_of(path)
            item = scan_one((found[0], path), {found[0]: found[1]}) if found else None
        if item is None:
            print(f"atlas: could not read: {home_rel(path)}", file=sys.stderr)
            return None, 1
        chosen.append(item)
    return chosen, 0


# shortcut: 3 levels and 100 files cover an artifact's supporting docs; raise both
# (and expect the clone to grow) if a page ever links a tree of notes.
LINK_DEPTH = 3
LINK_CAP = 100


def collect_linked(
    root: Path, depth: int = LINK_DEPTH, cap: int = LINK_CAP
) -> set[Path]:
    """Real files inside $HOME that `root` links to, followed a few levels deep."""
    home = HOME.resolve()
    found: set[Path] = set()
    seen = {root}
    queue: list[tuple[Path, int]] = [(root, 0)]
    while queue and len(found) < cap:
        source, level = queue.pop(0)
        if level >= depth:
            continue
        text = read_text(source)
        if text is None:
            continue
        for raw in link_refs(source, text):
            target = local_ref(raw)
            if target is None:
                continue
            path = Path(os.path.normpath(source.parent / target))
            if path in seen or "node_modules" in path.parts:
                continue
            try:
                path.resolve().relative_to(home)
            except ValueError:
                continue
            if path.is_dir():
                path = path / "index.html"
            if not path.is_file():
                continue
            seen.add(path)
            if len(found) >= cap:
                break
            found.add(path)
            if path.suffix.lower() in INDEX_EXTS:
                queue.append((path, level + 1))
    return found


def linked_note(linked: set[Path]) -> str:
    """The ` (+5 linked files)` suffix; empty when an artifact brought nothing."""
    if not linked:
        return ""
    word = "file" if len(linked) == 1 else "files"
    return f" (+{len(linked)} linked {word})"


def tree_hrefs(items: list[dict]) -> Href:
    """Page-relative hrefs: artifact copies by home path, previews under _preview/."""
    previews = {
        i["preview"]: f"_preview/{i['preview'].name}" for i in items if i.get("preview")
    }

    def href(path: Path) -> str:
        if path in previews:
            return previews[path]
        try:
            return path.relative_to(HOME).as_posix()
        except ValueError:
            return path.name

    return href


def staged_links(
    text: str,
    base: Path | None = None,
    page: str = "",
    previews: dict[Path, str] | None = None,
) -> str:
    """Point a staged HTML file's links at the copy that actually landed in it.

    `base` is the folder the links were written against, `page` this file's own
    path in the staged tree, and `previews` maps a collected Markdown file to its
    rendered copy under _preview/. A Markdown file that failed to render is
    simply absent, so its link is left as written rather than made broken.
    """
    rendered = previews or {}
    here = os.path.dirname(page) or "."

    def retarget(raw: str, rest: str) -> str | None:
        """Where `raw` landed in the tree, relative to this file, or None."""
        path = Path(os.path.normpath(raw))
        if not path.is_absolute():
            if base is None:
                return None
            path = Path(os.path.normpath(base / path))
        try:
            home_rel = path.relative_to(HOME).as_posix()
        except ValueError:
            return None
        landed = rendered.get(path)
        if landed is None:
            if not path.is_file():
                return None
            landed = home_rel
        return os.path.relpath(landed, here).replace(os.sep, "/") + rest

    def attr_repl(match: re.Match) -> str:
        head, rest = split_ref(html.unescape(match.group(1)).strip())
        target = local_ref(head)
        if target is None:
            return match.group(0)
        link = retarget(target, rest)
        if link is None:
            return match.group(0)
        before = match.group(0)[: match.start(1) - match.start(0)]
        return f'{before}{link}"'

    def file_repl(match: re.Match) -> str:
        head, rest = split_ref(unquote(match.group(0)[len("file://") :]))
        link = retarget(head, rest)
        return link if link is not None else match.group(0)

    return FILE_URI_RE.sub(file_repl, HTML_LINK_RE.sub(attr_repl, text))


def render_previews(paths: list[Path]) -> dict[Path, str]:
    """Rendered copies for the Markdown among `paths`; whatever fails drops out."""
    markdown = [p for p in paths if p.suffix.lower() in MD_EXTS]
    if not markdown or not ensure_deps():
        return {}
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        made = list(pool.map(render_preview, markdown))
    return {p: q for p, q in zip(markdown, made) if q is not None}


def stage_tree(
    items: list[dict],
    dest: Path,
    linked_previews: dict[Path, Path] | None = None,
) -> set[Path]:
    """Write the page, the artifact copies, their links and previews into `dest`.

    `linked_previews` maps a collected Markdown file to its rendered copy: both
    land in the tree and links to the Markdown are pointed at the rendered one.
    Returns the linked files copied alongside the artifacts, for the caller's
    summary line.
    """
    href = tree_hrefs(items)
    rendered = {p: f"_preview/{q.name}" for p, q in (linked_previews or {}).items()}
    for source, cache in (linked_previews or {}).items():
        out = dest / rendered[source]
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            staged_links(
                read_text(cache) or "", source.parent, rendered[source], rendered
            ),
            encoding="utf-8",
        )
    for item in items:
        page = href(item["path"])
        copy = dest / page
        copy.parent.mkdir(parents=True, exist_ok=True)
        text = (
            read_text(item["path"])
            if item["path"].suffix.lower() in HTML_EXTS
            else None
        )
        if text is None:
            shutil.copyfile(item["path"], copy)
        else:  # an artifact's links point at the staged copies, not the originals
            copy.write_text(
                staged_links(text, item["path"].parent, page, rendered),
                encoding="utf-8",
            )
        if item.get("preview"):
            out = dest / href(item["preview"])
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(
                staged_links(
                    read_text(item["preview"]) or "",
                    item["path"].parent,
                    href(item["preview"]),
                    rendered,
                ),
                encoding="utf-8",
            )
    linked = set().union(*(collect_linked(i["path"]) for i in items))
    linked -= {item["path"] for item in items}
    for path in linked:
        copy = dest / href(path)
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, copy)
    count = len(items)
    files = "artifact" if count == 1 else "artifacts"
    # The newest file's mtime, not the clock: an identical send must not churn.
    newest = datetime.fromtimestamp(max(i["mtime"] for i in items)).strftime(
        "%Y-%m-%d %H:%M"
    )
    dest.joinpath("index.html").write_text(
        build_html(
            items,
            [],
            href=href,
            title="atlas · sent for review",
            summary=f"{count} {files} sent for review",
            generated=newest,
        ),
        encoding="utf-8",
    )
    return linked


def mirror_tree(src: Path, dest: Path) -> None:
    """Make `dest` match `src`, deleting stale files but never touching .git."""
    for entry in dest.iterdir():
        if entry.name == ".git":
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    shutil.copytree(src, dest, dirs_exist_ok=True)


def git_run(args: list[str], cwd: Path) -> str:
    """Run one git command in `cwd`; on failure raise SendError with git's reason."""
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            check=False,
            capture_output=True,
            text=True,
            timeout=300,
        )
    except (OSError, subprocess.SubprocessError) as err:
        raise SendError(f"git {args[0]}: {err}") from None
    if proc.returncode != 0:
        lines = (proc.stderr or proc.stdout).strip().splitlines()
        reason = lines[-1] if lines else f"exit {proc.returncode}"
        raise SendError(f"git {args[0]}: {reason}")
    return proc.stdout


def sync_target(name: str, spec: dict, src: Path, message: str) -> bool:
    """Mirror the staged tree into the target's clone; return whether it pushed."""
    clone = SEND_DIR / name
    if (clone / ".git").is_dir():
        git_run(["fetch", "--quiet", "origin"], clone)
    else:
        SEND_DIR.mkdir(parents=True, exist_ok=True)
        git_run(["clone", "--quiet", spec["repo"], str(clone)], SEND_DIR)
    remote = f"origin/{spec['branch']}"
    known = bool(git_run(["branch", "-r", "--list", remote], clone).strip())
    if known:
        git_run(["reset", "--hard", remote], clone)  # a local mess heals itself
    mirror_tree(src, clone)
    git_run(["add", "-A"], clone)
    # A branch that does not exist yet gets its first commit even if the clone,
    # which followed some other default branch, happens to hold the same tree.
    if known and not git_run(["status", "--porcelain"], clone).strip():
        return False
    git_run(["commit", "--quiet", "--allow-empty", "-m", message], clone)
    git_run(["push", "--quiet", "origin", f"HEAD:{spec['branch']}"], clone)
    return True


def send(args: list[str]) -> int:
    """Publish the review inbox, or the given paths, to a configured git repo."""
    to: str | None = None
    paths: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--to":
            i += 1
            if i >= len(args):
                print(SEND_USAGE, file=sys.stderr)
                return 2
            to = args[i]
        elif arg.startswith("-"):
            print(SEND_USAGE, file=sys.stderr)
            return 2
        else:
            paths.append(arg)
        i += 1

    try:
        targets = send_config()
        notify = notify_config()
    except SendError as err:
        print(f"atlas: {err}", file=sys.stderr)
        return 1
    if not targets:
        print(f"{CONFIGURE_SEND}{home_rel(CONFIG)}", file=sys.stderr)
        return 1
    name, code = pick_target(targets, to)
    if name is None:
        return code

    scanned, _skipped = scan()
    chosen, code = select_for_send(scanned, paths)
    if chosen is None:
        return code
    if not chosen:
        print("atlas: nothing marked for review; nothing sent")
        return 0

    # Only the files actually going out pay for a cmark run.
    previews = render_previews([i["path"] for i in chosen])
    for item in chosen:
        item["preview"] = previews.get(item["path"])
    linked = set().union(*(collect_linked(i["path"]) for i in chosen))
    linked -= {i["path"] for i in chosen}
    linked_previews = render_previews(sorted(linked))

    count = len(chosen)
    files = "artifact" if count == 1 else "artifacts"
    sent = [f"{i['project']}/{i['rel']}" for i in chosen]
    shown = ", ".join(sent[:3]) + (f", +{count - 3} more" if count > 3 else "")
    with tempfile.TemporaryDirectory(prefix="atlas-send-") as tmp:
        stage_tree(chosen, Path(tmp), linked_previews)
        try:
            changed = sync_target(
                name,
                targets[name],
                Path(tmp),
                f"atlas send: {count} {files} ({date.today().isoformat()})",
            )
        except SendError as err:
            print(f"atlas: {err}", file=sys.stderr)
            return 1
    unchanged = "" if changed else " — no changes"
    print(
        f"atlas: sent {count} {files}{linked_note(linked)} to {name} ({shown}){unchanged}"
    )
    notify_push(changed, notify, sent)
    return 0


# --- main --------------------------------------------------------------------


def write_index(
    items: list[dict], state: dict[str, dict], skipped: tuple[Path, ...] | list[Path] = ()
) -> str:
    """Previews, state reconcile, rewrite OUTPUT; return the summary line."""
    if ensure_deps():
        markdown = [i for i in items if i["path"].suffix.lower() in MD_EXTS]
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            previews = pool.map(render_preview, [i["path"] for i in markdown])
            for item, preview in zip(markdown, previews):
                item["preview"] = preview
        prune_previews({i["preview"] for i in items if i.get("preview")})
    merged, tombstones = reconcile(items, state, skipped)
    save_state(merged)
    n_art = sum(1 for i in items if i["kind"] == "artifact")
    n_roots = len({i["project"] for i in items})
    OUTPUT.write_text(
        build_html(items, tombstones, load_manifest()["items"]), encoding="utf-8"
    )
    return (
        f"atlas: {n_art} artifacts, {len(items) - n_art} docs, "
        f"{len(inbox_items(items))} to review, {len(tombstones)} removed, "
        f"{n_roots} roots -> {home_rel(OUTPUT)}"
    )


def under_root(path: Path) -> bool:
    return any(root in path.parents for _, root in ROOTS)


def resolve_targets(args: list[str]) -> tuple[list[Path] | None, int]:
    targets: list[Path] = []
    for arg in args:
        path = Path(arg).expanduser().resolve()
        if not under_root(path):
            print(f"atlas: not under a scanned root: {arg}", file=sys.stderr)
            return None, 1
        if not path.is_file():
            print(f"atlas: no such file: {arg}", file=sys.stderr)
            return None, 1
        targets.append(path)
    return list(dict.fromkeys(targets)), 0


def theme_html(text: str) -> str | None:
    """Inject the house theme, or refresh the copy already in the page."""
    lead = "" if VIEWPORT_RE.search(text) else VIEWPORT_META + "\n"
    block = lead + "<!-- prettier-ignore -->\n" + THEME_BLOCK
    if THEMED_RE.search(text):
        return THEMED_RE.sub(lambda _match: block, text, count=1)
    at = text.lower().rfind("</head>")
    if at < 0:
        return None
    return text[:at] + block + "\n" + text[at:]


def theme(args: list[str]) -> int:
    """Give standalone HTML artifacts the house look."""
    if not args:
        print("usage: atlas theme <path>... | atlas theme --all", file=sys.stderr)
        return 2
    if args == ["--all"]:
        items, _skipped = scan()
        targets = [i["path"] for i in items if i["path"].suffix.lower() in HTML_EXTS]
    else:
        found, code = resolve_targets(args)
        if found is None:
            return code
        targets = found
    themed = 0
    for path in targets:
        rel = home_rel(path)
        if path.suffix.lower() not in HTML_EXTS:
            print(f"atlas: not an HTML file: {rel}", file=sys.stderr)
            continue
        text = read_text(path)
        if text is None:
            print(f"atlas: could not read: {rel}", file=sys.stderr)
            continue
        styled = theme_html(text)
        if styled is None:
            print(f"atlas: no </head>: {rel}", file=sys.stderr)
            continue
        if styled != text:
            try:
                path.write_text(styled, encoding="utf-8")
            except OSError as err:
                print(f"atlas: could not write {rel}: {err}", file=sys.stderr)
                continue
        themed += 1
    print(f"atlas: themed {themed} files")
    items, skipped = scan()
    print(write_index(items, load_state(), skipped))
    return 0


def review(args: list[str]) -> int:
    """Acknowledge artifacts by dropping their review marker."""
    if not args:
        print("usage: atlas review <path>... | atlas review --all", file=sys.stderr)
        return 2
    if args == ["--all"]:
        items, _skipped = scan()
        targets = [i["path"] for i in inbox_items(items)]
    else:
        targets, code = resolve_targets(args)
        if targets is None:
            return code
    for path in targets:
        strip_marker_file(path)
    print(f"atlas: {len(targets)} reviewed")
    items, skipped = scan()
    print(write_index(items, load_state(), skipped))
    return 0


def archive_list() -> int:
    """Show what the manifest holds, grouped by bucket."""
    items = load_manifest()["items"]
    if not items:
        print("atlas: nothing archived yet")
        return 0
    total = sum(int(i.get("size", 0)) for i in items)
    files = "file" if len(items) == 1 else "files"
    print(f"atlas: {len(items)} archived {files}, {human_size(total)}")
    buckets: dict[str, list[dict]] = {}
    for item in items:
        buckets.setdefault(str(item.get("bucket", "")), []).append(item)
    dated = sorted(bucket for bucket in buckets if not bucket.startswith("stories/"))
    stories = sorted(bucket for bucket in buckets if bucket.startswith("stories/"))
    stories.sort(
        key=lambda bucket: max(str(e.get("archived_on", "")) for e in buckets[bucket]),
        reverse=True,
    )
    for bucket in dated + stories:
        entries = buckets[bucket]
        size = sum(int(e.get("size", 0)) for e in entries)
        print(
            f"{bucket}  {len(entries)} {'file' if len(entries) == 1 else 'files'}  "
            f"{human_size(size)}  {home_rel(ARCHIVE / bucket)}"
        )
    return 0


def archive_restore(value: str, apply_move: bool) -> int:
    """Move one manifest entry back to its original path."""
    manifest = load_manifest()
    probe = str(Path(value).expanduser())
    match = next(
        (i for i in manifest["items"] if probe in (i.get("path"), i.get("dest"))),
        None,
    )
    if match is None:
        print(f"atlas: not in the archive: {value}", file=sys.stderr)
        return 1
    dest, original = Path(match["dest"]), Path(match["path"])
    if original.exists():
        print(f"atlas: original already exists: {home_rel(original)}", file=sys.stderr)
        return 1
    if not apply_move:
        print(f"atlas: would restore {home_rel(dest)} -> {home_rel(original)}")
        return 0
    try:
        original.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(dest), str(original))
    except OSError as err:
        print(f"atlas: could not restore {home_rel(dest)}: {err}", file=sys.stderr)
        return 1
    try:
        save_manifest([i for i in manifest["items"] if i is not match])
    except OSError as err:
        print(f"atlas: could not write manifest: {err}", file=sys.stderr)
        return 1
    print("atlas: restored 1 file")
    items, skipped = scan()
    print(write_index(items, load_state(), skipped))
    return 0


ARCHIVE_USAGE = (
    "usage: atlas archive [--older-than 6m] [--by quarter|month|week|story] "
    "[--story <ID>] [--apply] [--list] [--restore <path>]"
)

HELP = f"""\
atlas — one index of every Markdown/HTML artifact under your roots.

USAGE
  atlas                   rescan, rewrite ~/atlas.html, print one summary line
  atlas open              rescan, then open the index in the browser
  atlas theme <path>...   apply or refresh the house style on HTML artifacts
  atlas review <path>...  remove review markers, then refresh
  atlas review --all      acknowledge everything in the inbox
  atlas send [opts] [p]   publish the review inbox to a git repo
  atlas archive [opts]    plan moving stale artifacts into ~/archive
  atlas help              this text
  atlas --self-test       built-in checks of the parsing logic

AFTER ANY ARTIFACT EDIT
  Run `atlas`. Never hand-edit ~/atlas.html — each run rewrites it whole.

MARK FOR REVIEW (only when a human must look)
  Markdown: a `review: true` line inside the leading --- front matter.
  HTML:     <meta name="atlas-review" content="1"> in the head.
  Editing a file never queues it; the marker does. `atlas review` removes it.

HOUSE STYLE (HTML artifacts)
  Run `atlas theme <path>`. It injects or refreshes <style data-atlas-theme>;
  never hand-edit that block. Do not run `atlas theme --all` on app shells.

ARCHIVE (moves files; a dry run unless --apply)
  atlas archive [--older-than 6m] [--by quarter|month|week|story]
  atlas archive --story PER-1234   one ticket, ignores --older-than
  atlas archive --apply            perform the move
  atlas archive --list             show what is already archived
  atlas archive --restore <path> [--apply]
  A file's story comes from front matter `story:`/`ticket:`, then
  <meta name="atlas-story" content="PER-1234">, then a ticket id in the path.
  Story files land flat in ~/archive/stories/<ID>/.
  Files inside a git repo and files marked for review are never archived.
  Show the dry-run plan and get a human's OK before adding --apply.

SEND (publishes files off this machine)
  atlas send              send the review inbox (marked artifacts only)
  atlas send <path>...    send those files whether marked or not
  atlas send --to <name>  choose one when several targets are configured
  Targets live under `send.targets` in config.json: a name, a git `repo`
  (required) and a `branch` (default main). One target needs no --to.
  The repo gets index.html, each artifact at its home-relative path, the
  local files it links to, and previews of all Markdown under _preview/.
  Markdown ships twice: the source as text/plain, and links point at the
  rendered copy. Every send rewrites the tree whole.
  The clone lives in ~/.cache/atlas/send/. Never send the whole index;
  ask the human before sending anything.
  A `send.notify` entry (url, topic, optional site and token) posts to ntfy
  after a push that changed something; it never fails the send.

SCAN
  Roots are walked in parallel. A root still walking after {WALK_TIMEOUT} seconds
  is skipped for that run with a warning; its existing index entries stay put.

FILES
  ~/atlas.html                          generated index
  ~/.config/atlas/state.json            seen files, tombstones, story ids
  ~/.config/atlas/archive.json          archive manifest
  ~/.cache/atlas/preview/               rendered Markdown previews
  ~/.cache/atlas/send/                  one git clone per send target
  ~/.config/atlas/config.json           optional: roots, exclude_paths,
                                        output, archive, send

EXIT CODES
  0 ok · 1 refused or failed (not under a scanned root, missing file,
  restore conflict) · 2 bad usage
"""


def archive(args: list[str]) -> int:
    """Move stale artifacts into the archive; a dry run unless `--apply`."""
    older, by = "6m", "quarter"
    apply_move = list_only = False
    restore: str | None = None
    story: str | None = None
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--apply":
            apply_move = True
        elif arg == "--list":
            list_only = True
        elif arg in ("--older-than", "--by", "--restore", "--story"):
            i += 1
            if i >= len(args) or args[i].startswith("--"):
                print(ARCHIVE_USAGE, file=sys.stderr)
                return 2
            if arg == "--older-than":
                older = args[i]
            elif arg == "--by":
                by = args[i]
            elif arg == "--story":
                story = args[i]
            else:
                restore = args[i]
        else:
            print(ARCHIVE_USAGE, file=sys.stderr)
            return 2
        i += 1

    if story is not None:
        wanted = normalize_story(story)
        if wanted is None:
            print(f"atlas: bad story: {story}", file=sys.stderr)
            return 2
        story = wanted
    if by not in BUCKETS:
        print(f"atlas: bad bucket: {by}", file=sys.stderr)
        return 2
    try:
        cutoff = parse_age(older)
    except ValueError:
        print(f"atlas: bad age: {older}", file=sys.stderr)
        return 2

    if list_only:
        return archive_list()
    if restore is not None:
        return archive_restore(restore, apply_move)

    selected: list[tuple[dict, str, int]] = []
    skipped_repo = skipped_marked = 0
    scanned, _skipped_roots = scan()
    for item in scanned:
        path = item["path"]
        if item["kind"] != "artifact":
            continue
        when = datetime.fromtimestamp(item["mtime"]).date()
        found = item.get("story")
        if story is not None:
            if found != story:
                continue
            bucket = f"stories/{story}"
        else:
            if when >= cutoff:
                continue
            bucket = (
                f"stories/{found}" if by == "story" and found else bucket_for(when, by)
            )
        if item.get("marked"):
            skipped_marked += 1
            continue
        if in_repo(path):
            skipped_repo += 1
            continue
        try:
            size = path.stat().st_size
        except OSError:
            continue
        selected.append((item, bucket, size))

    buckets: dict[str, list[tuple[dict, str, int]]] = {}
    for entry in selected:
        buckets.setdefault(entry[1], []).append(entry)
    files = "file" if len(selected) == 1 else "files"
    label = f" for {story}" if story else ""
    header = f"atlas: {len(selected)} {files}{label} -> {home_rel(ARCHIVE)}"
    if not apply_move:
        header += " (dry run; add --apply to move)"
    print(header)
    for bucket, entries in sorted(
        buckets.items(), key=lambda kv: (-max(e[0]["mtime"] for e in kv[1]), kv[0])
    ):
        size = sum(e[2] for e in entries)
        line = (
            f"{bucket}  {len(entries)} {'file' if len(entries) == 1 else 'files'}  "
            f"{human_size(size)}"
        )
        if bucket.startswith("stories/"):
            days = [datetime.fromtimestamp(e[0]["mtime"]).date() for e in entries]
            line += f"  ({min(days)} → {max(days)})"
        print(line)
    skipped = []
    if skipped_repo:
        skipped.append(f"{skipped_repo} in a git repo")
    if skipped_marked:
        skipped.append(f"{skipped_marked} marked for review")
    if skipped:
        print(f"skipped: {', '.join(skipped)}")
    if not apply_move:
        return 0

    manifest = load_manifest()
    moved: list[Path] = []
    for item, bucket, size in selected:
        path = item["path"]
        rel = home_rel(path)
        try:
            dest = unique_dest(dest_for(bucket, path))
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(path), str(dest))
        except (OSError, ValueError) as err:
            print(f"atlas: could not archive {rel}: {err}", file=sys.stderr)
            continue
        manifest["items"].append(
            {
                "path": str(path),
                "dest": str(dest),
                "bucket": bucket,
                "archived_on": date.today().isoformat(),
                "size": size,
            }
        )
        moved.append(path)
        prune_empty(path.parent)

    if moved:
        try:
            save_manifest(manifest["items"])
        except OSError as err:
            print(f"atlas: could not write manifest: {err}", file=sys.stderr)
            return 1

    state = load_state()
    for path in moved:
        state.pop(str(path), None)
    items, skipped_roots = scan()
    print(write_index(items, state, skipped_roots))
    return 0


def main(argv: list[str]) -> int:
    if argv in (["help"], ["--help"], ["-h"]):
        print(HELP)
        return 0
    if argv == ["--self-test"]:
        self_test()
        print("self-test ok")
        return 0
    if argv[:1] == ["archive"]:
        return archive(argv[1:])
    if argv[:1] == ["theme"]:
        return theme(argv[1:])
    if argv[:1] == ["review"]:
        return review(argv[1:])
    if argv[:1] == ["send"]:
        return send(argv[1:])
    if argv not in ([], ["open"]):
        print(
            f"atlas: unknown argument: {argv[0]} "
            "(use `atlas`, `atlas open`, `atlas archive`, `atlas theme`, `atlas review`, "
            "`atlas send` or `atlas --self-test`; `atlas help` explains them)",
            file=sys.stderr,
        )
        return 2

    items, skipped = scan()
    print(write_index(items, load_state(), skipped))

    if argv == ["open"]:
        opener = "open" if sys.platform == "darwin" else "xdg-open"
        try:
            subprocess.run([opener, str(OUTPUT)], check=True)
        except (OSError, subprocess.CalledProcessError) as err:
            print(f"atlas: could not open the browser: {err}", file=sys.stderr)
            return 1
    return 0


def cli() -> None:
    sys.exit(main(sys.argv[1:]))


if __name__ == "__main__":
    cli()
