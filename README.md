# atlas

`atlas` walks your Markdown and HTML artifacts, diffs them against the last run,
and rewrites a single themed index at `~/atlas.html`. Files that disappeared
become tombstones in the Removed section instead of vanishing from the index.
Artifacts marked for review sit in an inbox at the top of the page.

Single file, standard library only.

## Install

```sh
pipx install atlas-index
```

> **Note:** the PyPI project is `atlas-index`, not `atlas`. `pip install atlas`
> installs an unrelated package. The command it installs is still `atlas`.

Markdown previews are rendered with [`cmark-gfm`](https://github.com/github/cmark-gfm).
If it is missing, `atlas` offers to install it with `brew` (macOS) or `pacman`
(other Linux). Without it, the index is still written, just without previews.

## Usage

```sh
atlas              # rescan, rewrite ~/atlas.html
atlas open         # rescan, then open the index in the browser
atlas review ~/dev/project/plan.html   # acknowledge artifacts
atlas review --all                     # acknowledge everything in the inbox
atlas theme ~/dev/project/plan.html    # inject/refresh the house theme
atlas theme --all                      # theme every indexed HTML file
atlas --self-test  # run the built-in assert-based checks
```

Review markers: `review: true` in a Markdown front-matter block, or
`<meta name="atlas-review" content="1">` in an HTML `<head>`. `atlas review`
removes the marker, so the file drops out of the inbox.

`atlas theme` replaces an existing `<style data-atlas-theme>` block, so it is
safe to re-run.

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
  "output": "~/atlas.html"
}
```

- `roots` — display label to directory, in the order the index shows them.
- `exclude_paths` — whole subtrees to skip (full paths, not basenames).
- `output` — where the index is written.

A malformed `config.json` prints a warning and falls back to the defaults.
State lives in `~/.config/atlas/state.json`, rendered previews in
`~/.cache/atlas/preview`.

## License

MIT
