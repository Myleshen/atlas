#!/usr/bin/env python3
"""atlas — index every Markdown/HTML artifact under the scanned roots.

Running `atlas` walks ROOTS, diffs the result against the previous run kept in
STATE, and rewrites OUTPUT (~/atlas.html). Files that disappeared become
tombstones in the Removed section instead of vanishing from the index.

`atlas review <path>...` acknowledges artifacts (and clears their in-file
review marker) so they leave the inbox at the top of the index.

`atlas --self-test` runs the assert-based checks of the parsing logic.
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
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

# Preview rendering is one cmark process per file; a handful in flight hides the
# fork cost without hammering the machine.
WORKERS = min(8, os.cpu_count() or 4)

CONFIG = HOME / ".config" / "atlas" / "config.json"


def apply_config(path: Path = CONFIG) -> None:
    """Let `config.json` override ROOTS, EXCLUDE_PATHS and OUTPUT.

    Absent config, the defaults above stand. Malformed config warns and keeps
    the defaults rather than failing the whole run.
    """
    global ROOTS, EXCLUDE_PATHS, OUTPUT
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


apply_config()

# Markdown is rendered by GitHub's own renderer so previews match github.com.
CMARK = "cmark-gfm"
CMARK_ARGS = [
    CMARK, "-e", "table", "-e", "strikethrough", "-e", "autolink",
    "-e", "tasklist", "-e", "tagfilter",
    # --unsafe keeps raw HTML in your own notes (<details>, <sub>); files are local.
    "--unsafe",
]

SKIP_PREFIXES = ("http:", "https:", "mailto:", "data:", "javascript:")

# Review marker: `review: true` in leading Markdown front matter, or a meta tag
# anywhere in an HTML file. Attribute order and quoting are free; the name is
# matched case-insensitively.
FRONT_MATTER_RE = re.compile(
    r"\A---[ \t]*\r?\n(.*?)(^---[ \t]*$|^\.\.\.[ \t]*$)", re.M | re.S
)
HTML_MARKER_LINE_RE = re.compile(
    r"(?im)^[ \t]*<meta\b(?=[^>]*\bname\s*=\s*[\"']?atlas-review[\"']?)[^>]*>[ \t]*\r?\n?"
)
HTML_MARKER_RE = re.compile(
    r"(?is)<meta\b(?=[^>]*\bname\s*=\s*[\"']?atlas-review[\"']?)[^>]*>"
)
REVIEW_VALUES = {"true", "yes", "1"}

MD_LINK_RE = re.compile(r"\]\(\s*([^)\s]+)")
MD_ANCHOR_RE = re.compile(r"(?is)<a\s[^>]*href\s*=\s*[\"']([^\"']+)[\"']")
HTML_LINK_RE = re.compile(r"(?is)(?:href|src)\s*=\s*[\"']([^\"']+)[\"']")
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
        if line.startswith("```") or line.startswith("~~~"):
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


def root_of(path: Path) -> tuple[str, Path] | None:
    """Which scanned root owns `path` (tombstones derive this from the stored path)."""
    for label, root in ROOTS:
        if root in path.parents:
            return label, root
    return None


def fmt_mtime(mtime: float) -> str:
    return datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M")


# --- scanning ----------------------------------------------------------------


def iter_files() -> list[tuple[str, Path]]:
    found: list[tuple[str, Path]] = []
    for label, root in ROOTS:
        if not root.is_dir():
            continue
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


def read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def scan() -> list[dict]:
    roots = dict(ROOTS)
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        results = pool.map(lambda found: scan_one(found, roots), iter_files())
        return [item for item in results if item is not None]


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


def reconcile(items: list[dict], state: dict[str, dict]) -> tuple[dict[str, dict], list[dict]]:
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
        tomb = {k: entry.get(k) for k in STATE_KEYS}
        tomb["removed_on"] = tomb.get("removed_on") or today
        merged[key] = tomb
        tombstones.append({**tomb, "path": key})
    return merged, tombstones


def inbox_items(items: list[dict]) -> list[dict]:
    """Only artifacts an agent explicitly marked; nothing queues by default."""
    return [item for item in items if item["kind"] == "artifact" and item.get("marked")]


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
pre{background:#101315;border:1px solid var(--line);border-radius:6px;padding:.7rem .85rem;
overflow-x:auto;font-size:.88em;margin:.6rem 0}
pre code{background:none;border:none;padding:0}
table{width:100%;border-collapse:collapse;margin:.75rem 0;font-size:.92em}
th,td{text-align:left;padding:.45rem .6rem;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--dim);font-weight:600;font-size:.85em;text-transform:uppercase;letter-spacing:.04em}
tr:last-child td{border-bottom:none}
blockquote{margin:1rem 0;padding:.5rem .9rem;border-left:3px solid var(--line);color:var(--dim)}
hr{border:0;border-top:1px solid var(--line);margin:2rem 0}
img{max-width:100%}
input,textarea,select,button{font:inherit;color:var(--text);background:#101315;
border:1px solid var(--line);border-radius:5px}
button,select{cursor:pointer;background:var(--panel)}
input:focus,textarea:focus,select:focus{outline:none;border-color:var(--accent)}
input[type=checkbox],input[type=radio]{accent-color:var(--accent)}
button.primary,.opt.on{color:var(--bg)}
::selection{background:var(--accent);color:var(--bg)}
"""

# The block `atlas theme` injects into standalone HTML artifacts.
THEME_RE = re.compile(r"<style data-atlas-theme>.*?</style>", re.DOTALL)
THEME_BLOCK = f'<style data-atlas-theme>\n{THEME}\n</style>'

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


def row_html(item: dict, sub: str = "") -> str:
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
        f'<td class="ttl"><a class="t" href="{esc(target.as_uri())}" title="{esc(path)}">'
        f'{esc(item["title"])}</a>'
        f'<a class="path" href="{esc(path.as_uri())}" title="source: {esc(path)}">'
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
            [row_html(i, sub) for i in artifacts],
        )
    if docs:
        body += (
            f'<details class="docs" data-key="{esc(prefix + key)}/docs">'
            f"<summary>repo docs ({len(docs)})</summary>"
            + table_html(
                ("artifact", when, "summary"),
                [row_html(i, sub) for i in docs],
            )
            + "</details>"
        )
    return head + body + "</div></details>"


def root_html(
    name: str, items: list[dict], when: str = "modified", prefix: str = ""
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
    body = "".join(proj_html(name, sub, rows, when, prefix) for sub, rows in ordered)
    return (
        f'<details class="root" data-key="{esc(prefix + "root:" + name)}"'
        f' data-name="{esc(name.lower())}"'
        f' data-newest="{int(newest)}">'
        f'<summary>~/{esc(name)} <span class="count">{len(items)} '
        f"{'file' if len(items) == 1 else 'files'} · {len(ordered)} "
        f"{'project' if len(ordered) == 1 else 'projects'}</span></summary>"
        f'<div class="rbody">{body}</div></details>'
    )


def inbox_html(items: list[dict]) -> str:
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


def build_html(items: list[dict], tombstones: list[dict]) -> str:
    generated = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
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
    inbox = inbox_html(review)
    sections = inbox + "".join(root_html(name, rows) for name, rows in ordered)
    review_meta = f" · {len(review)} to review" if review else ""
    empty = (
        '<p id="empty">No artifacts yet — nothing indexed under the scanned roots.</p>'
        if not items
        else ""
    )
    roots = " · ".join(f"~/{name}" for name, _ in ROOTS)
    # Collapsed by default and absent entirely while there is nothing removed.
    removed_section = (
        '<section id="removed">'
        '<h2 id="removed-heading">removed</h2>'
        f'<details data-key="removed"><summary>Removed ({len(tombs)})</summary>'
        + "".join(
            root_html(name, rows, when="removed", prefix="removed:")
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
<title>atlas</title>
<link rel="icon" href="{FAVICON}">
<style>{CSS}</style>
</head>
<body>
<header>
<h1 id="atlas">atlas</h1>
<p class="meta">Generated {generated} · {n_art} artifacts · {n_doc} docs{review_meta} · {len(tombstones)} removed</p>
<p class="meta">Roots: {esc(roots)}</p>
</header>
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
{removed_section}
<script>{JS}</script>
</body>
</html>
"""


# --- self-test ---------------------------------------------------------------


def self_test() -> None:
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


def wrap_preview(body: str, path: Path) -> str:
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


def render_preview(path: Path) -> Path | None:
    text = strip_front_matter(path.read_text(encoding="utf-8", errors="replace"))
    digest = hashlib.sha1(str(path).encode() + b"\0" + text.encode()).hexdigest()[:16]
    out = PREVIEW_DIR / f"{digest}.html"
    # shortcut: a cached preview keeps the CSS it was rendered with; wipe
    # ~/.cache/atlas/preview after changing PREVIEW_CSS.
    if out.exists():
        return out
    try:
        proc = subprocess.run(
            CMARK_ARGS,
            input=text,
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


# --- main --------------------------------------------------------------------


def write_index(items: list[dict], state: dict[str, dict]) -> str:
    """Previews, state reconcile, rewrite OUTPUT; return the summary line."""
    if ensure_deps():
        markdown = [i for i in items if i["path"].suffix.lower() in MD_EXTS]
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            previews = pool.map(render_preview, [i["path"] for i in markdown])
            for item, preview in zip(markdown, previews):
                item["preview"] = preview
        prune_previews({i["preview"] for i in items if i.get("preview")})
    merged, tombstones = reconcile(items, state)
    save_state(merged)
    n_art = sum(1 for i in items if i["kind"] == "artifact")
    n_roots = len({i["project"] for i in items})
    OUTPUT.write_text(build_html(items, tombstones), encoding="utf-8")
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
    if THEME_RE.search(text):
        return THEME_RE.sub(lambda _match: THEME_BLOCK, text, count=1)
    at = text.lower().rfind("</head>")
    if at < 0:
        return None
    return text[:at] + THEME_BLOCK + "\n" + text[at:]


def theme(args: list[str]) -> int:
    """Give standalone HTML artifacts the house look."""
    if not args:
        print("usage: atlas theme <path>... | atlas theme --all", file=sys.stderr)
        return 2
    if args == ["--all"]:
        targets = [i["path"] for i in scan() if i["path"].suffix.lower() in HTML_EXTS]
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
    print(write_index(scan(), load_state()))
    return 0


def review(args: list[str]) -> int:
    """Acknowledge artifacts by dropping their review marker."""
    if not args:
        print("usage: atlas review <path>... | atlas review --all", file=sys.stderr)
        return 2
    if args == ["--all"]:
        targets = [i["path"] for i in inbox_items(scan())]
    else:
        targets, code = resolve_targets(args)
        if targets is None:
            return code
    for path in targets:
        strip_marker_file(path)
    print(f"atlas: {len(targets)} reviewed")
    print(write_index(scan(), load_state()))
    return 0


def main(argv: list[str]) -> int:
    if argv == ["--self-test"]:
        self_test()
        print("self-test ok")
        return 0
    if argv[:1] == ["theme"]:
        return theme(argv[1:])
    if argv[:1] == ["review"]:
        return review(argv[1:])
    if argv not in ([], ["open"]):
        print(
            f"atlas: unknown argument: {argv[0]} "
            "(use `atlas`, `atlas open`, `atlas theme`, `atlas review` or `atlas --self-test`)",
            file=sys.stderr,
        )
        return 2

    print(write_index(scan(), load_state()))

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
