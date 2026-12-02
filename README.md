# atlas

`atlas` walks your Markdown and HTML artifacts, diffs them against the last run,
and rewrites a single themed index at `~/atlas.html`. Files that disappeared
become tombstones in the Removed section instead of vanishing from the index.
Artifacts marked for review sit in an inbox at the top of the page.

Single file, standard library only.

## Install

Grab the single-file script from the latest GitHub release:

```sh
curl -fsSL https://github.com/Myleshen/atlas/releases/latest/download/atlas -o ~/.local/bin/atlas && chmod +x ~/.local/bin/atlas
```

Or take the versioned tarball from the
[latest release](https://github.com/Myleshen/atlas/releases/latest) — it holds
`atlas`, `LICENSE`, `README.md`, `pyproject.toml` and `src/atlas_index.py`:

```sh
tar -xzf atlas-1.11.0.tar.gz
```

Every release also ships `SHA256SUMS` for both assets, so you can verify with
both files in the same directory:

```sh
shasum -a 256 -c SHA256SUMS
```

Configuration is optional and lives in `~/.config/atlas/config.json`; see
[Config](#config).

Markdown previews are rendered with [`cmark-gfm`](https://github.com/github/cmark-gfm).
If it is missing, `atlas` offers to install it with `brew` (macOS) or `pacman`
(other Linux). Without it, the index is still written, just without previews.

## Usage

```sh
atlas              # rescan, rewrite ~/atlas.html
atlas open         # rescan, then open the index in the browser
atlas review ~/dev/project/plan.html   # acknowledge artifacts
atlas review --all                     # acknowledge everything in the inbox
atlas send         # publish the review inbox to a private git repo
atlas archive      # plan moving artifacts older than 6 months into ~/archive
atlas archive --apply                  # do it; files in a git repo are never moved
atlas archive --story PER-1234         # one ticket, whatever the file age
atlas theme ~/dev/project/plan.html    # inject/refresh the house theme
atlas theme --all                      # theme every indexed HTML file
atlas --self-test  # run the built-in assert-based checks
atlas help         # the full command guide, written for agents
```

Review markers: `review: true` in a Markdown front-matter block, or
`<meta name="atlas-review" content="1">` in an HTML `<head>`. `atlas review`
removes the marker, so the file drops out of the inbox.

`atlas theme` replaces an existing `<style data-atlas-theme>` block, so it is
safe to re-run.

`atlas archive` is a dry run unless you pass `--apply`, and it never moves a
file inside a git repo. `atlas archive --list` shows what it holds.

A file's story comes from the file first, in this order: a `story:` or `ticket:`
key in Markdown front matter, an `<meta name="atlas-story" content="PER-1234">`
tag in an HTML page, then an id in the path (`~/dev/p/PER-1234/plan.md`).
`--by story` archives tagged files flat into `~/archive/stories/<ID>/`; files
without a story fall back to the quarter bucket as before. `--story <ID>`
selects only that ticket and ignores `--older-than`, which is how you close one
story in one go.

## Config

Optional. Create `~/.config/atlas/config.json` to override the defaults; any key
you leave out keeps its default.

```json
{
  "roots": {
    "dev": "~/dev",
    "learning": "~/learning",
    "Downloads": "~/Downloads",
    "dot-files": "~/dot-files"
  },
  "exclude_paths": ["~/dev/obsidian-notes", "~/dev/resume/sources"],
  "output": "~/atlas.html",
  "archive": "~/archive"
}
```

- `roots` — display label to directory, in the order the index shows them.
- `exclude_paths` — whole subtrees to skip (full paths, not basenames).
- `output` — where the index is written.
- `archive` — where `atlas archive` moves stale artifacts.

A malformed `config.json` prints a warning and falls back to the defaults.
State lives in `~/.config/atlas/state.json`, rendered previews in
`~/.cache/atlas/preview`.

## Sending to a git repo

`atlas send` copies the review inbox — the files carrying a review marker —
into a private git repo, so a human can read them on another machine.
`atlas send <path>...` sends those files whether they are marked or not.

```json
{
  "send": {
    "targets": {
      "review": { "repo": "git@github.com:Myleshen/atlas-review.git", "branch": "main" }
    }
  }
}
```

`repo` is required and `branch` defaults to `main`. One target means a bare
`atlas send`; several need `--to <name>`.

An optional `notify` block next to `targets` posts to ntfy after a push that
changed something — never on a no-op or a failure, and a dead listener only
prints a warning:

```json
"notify": { "url": "https://ntfy.myleshenp.dev", "topic": "atlas-review",
            "site": "https://atlas.myleshenp.dev", "token": "" }
```

The other machine subscribes with `ntfy subscribe atlas-review` and pulls when
the message arrives; `site` is only the click target, `token` goes out as
`Authorization: Bearer`.

The repo gets `index.html`, each artifact at its home-relative path
(`dev/foo/PLAN.md`, so links between artifacts keep working), the local files
the artifacts link to, and the rendered preview of every Markdown file under
`_preview/`. Linked Markdown ships twice on purpose: the source stays there as
`text/plain`, and the links point at its rendered copy, so a click lands on a
page instead of raw Markdown. Every send rewrites the tree whole, so the repo
always mirrors the last one — nothing accumulates.

The clone lives in `~/.cache/atlas/send/<target>/` and is fetched, hard-reset
and pushed on each run, so a local mess heals itself. To read it on another
machine, pull on a cron:

```sh
*/15 * * * * git -C ~/atlas-review pull --ff-only --quiet
```

## License

MIT
