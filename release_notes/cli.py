"""Command-line interface for xai-release-notes."""

from __future__ import annotations

import argparse
import io
import os
import sys
from pathlib import Path

from . import __version__
from .formatter import format_release_notes
from .git_reader import (
    GitError,
    enrich_prs_via_github,
    ensure_git_repo,
    extract_merged_prs,
    get_github_remote_slug,
    read_commits,
    resolve_previous_tag,
)
from .parser import group_changes
from .xai_client import (
    DEFAULT_XAI_BASE_URL,
    DEFAULT_XAI_MODEL,
    XAIError,
    draft_release_notes,
)


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="release-notes",
        description=(
            "Read git commits and merged PR titles between two tags, group them by "
            "conventional commit type (feat, fix, perf, breaking), and draft user-facing "
            "release notes and migration warnings via the xAI API."
        ),
    )
    parser.add_argument(
        "from_tag",
        nargs="?",
        help="Starting git tag (exclusive).",
    )
    parser.add_argument(
        "to_tag",
        nargs="?",
        help="Ending git tag (inclusive).",
    )
    parser.add_argument(
        "--from",
        dest="from_flag",
        default=None,
        help="Starting git tag (exclusive). Overrides positional from_tag.",
    )
    parser.add_argument(
        "--to",
        dest="to_flag",
        default=None,
        help=(
            "Ending git tag (inclusive). Overrides positional to_tag. "
            "If --from is omitted, the preceding tag is auto-detected."
        ),
    )
    parser.add_argument(
        "--repo",
        type=Path,
        default=Path("."),
        help="Path to the git repository (default: current directory).",
    )
    parser.add_argument(
        "--format",
        dest="output_format",
        choices=["md", "json"],
        default="md",
        help="Output format: 'md' or 'json' (default: md).",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Offline testing mode: synthesize notes locally without calling the xAI API.",
    )
    parser.add_argument(
        "--output",
        "-o",
        type=Path,
        default=None,
        help="Write rendered release notes to this file instead of stdout.",
    )
    parser.add_argument(
        "--model",
        default=None,
        help=f"xAI model ID (default: $XAI_MODEL or {DEFAULT_XAI_MODEL}).",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help=f"xAI API base URL (default: $XAI_BASE_URL or {DEFAULT_XAI_BASE_URL}).",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=60,
        help="HTTP request timeout in seconds (default: 60).",
    )
    parser.add_argument(
        "--first-parent",
        action="store_true",
        help="Only follow first-parent commits when reading git log.",
    )
    parser.add_argument(
        "--github",
        action="store_true",
        help="Enrich merge commits lacking PR titles via the GitHub API (ignored with --mock).",
    )
    parser.add_argument(
        "--github-repo",
        default=None,
        help="GitHub repository slug 'owner/repo' (defaults to GITHUB_REPOSITORY or origin remote).",
    )
    parser.add_argument(
        "--include-other",
        action="store_true",
        help="Provide non-feat/fix/perf/breaking commits as supplementary context to xAI.",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Log diagnostic progress messages to stderr.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def _resolve_tags(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    repo_root: Path,
) -> tuple[str, str]:
    """Resolve and validate the from_tag and to_tag pair."""
    from_tag = args.from_flag or args.from_tag
    to_tag = args.to_flag or args.to_tag

    # Support '--to v1.2.0' without '--from' by auto-detecting the prior tag.
    if args.to_flag and not from_tag:
        from_tag = resolve_previous_tag(repo_root, args.to_flag)
        return from_tag, args.to_flag

    if not from_tag or not to_tag:
        parser.error(
            "Provide both from_tag and to_tag (e.g. 'release-notes v1.0.0 v1.1.0' "
            "or '--from v1.0.0 --to v1.1.0', or '--to v1.1.0' to auto-detect the previous tag)."
        )

    return from_tag, to_tag


def _configure_stdio() -> None:
    """Ensure stdout/stderr support UTF-8 cleanly on Windows consoles and pipes."""
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    """Run the release-notes CLI and return an exit status code."""
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)

    api_key = (os.environ.get("XAI_API_KEY") or "").strip()
    if not args.mock and not api_key:
        print(
            "Error: XAI_API_KEY environment variable is required unless --mock is specified.",
            file=sys.stderr,
        )
        return 1

    model = args.model or os.environ.get("XAI_MODEL") or DEFAULT_XAI_MODEL
    base_url = args.base_url or os.environ.get("XAI_BASE_URL") or DEFAULT_XAI_BASE_URL

    try:
        repo_root = ensure_git_repo(args.repo)
        from_tag, to_tag = _resolve_tags(parser, args, repo_root)

        if args.verbose:
            print(
                f"Reading commits and merged PRs from {from_tag}..{to_tag} in {repo_root}",
                file=sys.stderr,
            )

        commits = read_commits(
            repo_root,
            from_tag,
            to_tag,
            first_parent=args.first_parent,
        )
        merged_prs = extract_merged_prs(commits)

        if args.github and not args.mock:
            slug = (
                args.github_repo
                or os.environ.get("GITHUB_REPOSITORY")
                or get_github_remote_slug(repo_root)
            )
            if slug:
                merged_prs = enrich_prs_via_github(
                    merged_prs,
                    slug,
                    timeout=min(args.timeout, 30),
                )
            elif args.verbose:
                print(
                    "Warning: --github set, but could not determine owner/repo slug.",
                    file=sys.stderr,
                )

        grouped = group_changes(from_tag, to_tag, commits, merged_prs)

        if args.verbose:
            print(
                (
                    f"Grouped {grouped.total_commits} commits and {grouped.total_prs} PRs -> "
                    f"breaking={len(grouped.breaking)}, feat={len(grouped.feat)}, "
                    f"perf={len(grouped.perf)}, fix={len(grouped.fix)}, other={len(grouped.other)}"
                ),
                file=sys.stderr,
            )

        result = draft_release_notes(
            grouped,
            mock=args.mock,
            api_key=api_key,
            model=model,
            base_url=base_url,
            timeout=args.timeout,
            include_other=args.include_other,
        )
        rendered = format_release_notes(result, args.output_format)

        if args.output is not None:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(rendered, encoding="utf-8")
            if args.verbose:
                print(f"Wrote {args.output_format} release notes to {args.output}", file=sys.stderr)
        else:
            sys.stdout.write(rendered)

        return 0
    except (GitError, XAIError, ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
