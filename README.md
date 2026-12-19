# xai-release-notes

A zero-dependency Python CLI tool that reads git commits and merged pull request titles between two tags, groups changes by Conventional Commit type (`feat`, `fix`, `perf`, `breaking`), and drafts clean user-facing release notes and migration warnings using the [xAI API](https://api.x.ai/v1).

## Features

- **Git & Merged PR Parsing**: Reads commits in `from_tag..to_tag`, extracts PR titles from both GitHub/GitLab merge commits (`Merge pull request #123` + body) and squash-merge commits (`... (#123)`), and deduplicates matching commit/PR titles.
- **Conventional Commit Grouping**: Organizes entries into `breaking` (`!`, `BREAKING CHANGE:`, or `breaking:`), `feat`, `fix`, and `perf`.
- **xAI API Integration**: Calls `POST https://api.x.ai/v1/chat/completions` using `XAI_API_KEY` (default model `grok-4.7`) with retry handling and verified git commit/PR references.
- **Output Formats**: Supports `--format md` (Markdown) and `--format json` (structured JSON).
- **Offline Mock Mode**: Supports `--mock` for completely offline deterministic testing without `XAI_API_KEY` or network access.
- **GitHub Actions Ready**: Includes a sample workflow at [`.github/workflows/release-notes.yml`](.github/workflows/release-notes.yml).

## Installation

Requires Python 3.10+ and `git`.

```bash
pip install .
```

Or run directly from the repository root without installing:

```bash
python -m release_notes --help
```

## Usage

### Live xAI API Mode

```bash
export XAI_API_KEY="xai-..."

# Markdown output (default)
release-notes v1.0.0 v1.1.0

# Structured JSON output written to a file
release-notes --from v1.0.0 --to v1.1.0 --format json --output release-notes.json
```

### Offline Mock Mode

```bash
release-notes v1.0.0 v1.1.0 --mock --format md
release-notes v1.0.0 v1.1.0 --mock --format json
```

### Auto-detecting the Previous Tag

If `--to` is provided without `--from`, the CLI locates the previous reachable tag using `git describe --tags --abbrev=0 <to>^`:

```bash
release-notes --to v1.1.0 --mock
```

## CLI Options

| Flag | Description | Default |
| --- | --- | --- |
| `from_tag`, `to_tag` | Positional start (exclusive) and end (inclusive) tags | — |
| `--from`, `--to` | Named start and end tags | — |
| `--repo PATH` | Path to git repository | `.` |
| `--format md\|json` | Output format | `md` |
| `--mock` | Offline mode (no network calls, no `XAI_API_KEY` needed) | `false` |
| `-o`, `--output PATH` | Write output to a file instead of stdout | stdout |
| `--model MODEL` | xAI model identifier | `$XAI_MODEL` or `grok-4.7` |
| `--base-url URL` | xAI API base URL | `$XAI_BASE_URL` or `https://api.x.ai/v1` |
| `--timeout SEC` | HTTP timeout in seconds | `60` |
| `--first-parent` | Follow only first-parent git history | `false` |
| `--github` | Enrich empty merge-commit PR titles via GitHub API | `false` |
| `--github-repo SLUG` | Explicit `owner/repo` slug for `--github` | `origin` / `$GITHUB_REPOSITORY` |
| `--include-other` | Send non-`feat`/`fix`/`perf`/`breaking` commits as LLM context | `false` |
| `-v`, `--verbose` | Print diagnostic progress to `stderr` | `false` |

## Environment Variables

- `XAI_API_KEY`: Required unless `--mock` is passed.
- `XAI_MODEL`: Optional override for the xAI model name (default: `grok-4.7`).
- `XAI_BASE_URL`: Optional override for the API base URL (default: `https://api.x.ai/v1`).
- `GITHUB_TOKEN` / `GH_TOKEN`: Optional token used when `--github` is enabled.

## GitHub Actions

See [`.github/workflows/release-notes.yml`](.github/workflows/release-notes.yml) for a full workflow triggered on `v*` tag pushes and `workflow_dispatch`. Add `XAI_API_KEY` in **Repository Settings -> Secrets and variables -> Actions**.

## Running Tests

```bash
python -m unittest discover -s tests -v
```
