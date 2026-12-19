"""Git repository inspection and merged pull request extraction."""

from __future__ import annotations

import json
import os
import re
import ssl
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

from .models import CommitInfo, PullRequestInfo

RECORD_SEP = "\x1e"
FIELD_SEP = "\x1f"

_GITHUB_MERGE_RE = re.compile(r"^Merge pull request #(?P<number>\d+)\b", re.IGNORECASE)
_ALT_PR_MERGE_RE = re.compile(
    r"^(?:Merged PR|Pull request)\s+#?(?P<number>\d+):\s*(?P<title>.+)$",
    re.IGNORECASE,
)
_SQUASH_PR_RE = re.compile(r"^(?P<title>.+?)\s+\(#(?P<number>\d+)\)\s*$")
_GITHUB_REMOTE_RE = re.compile(
    r"github\.com[:/](?P<slug>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)


class GitError(RuntimeError):
    """Raised when git inspection fails or a tag/ref is invalid."""


def _run_git(repo_path: Path, args: list[str]) -> str:
    """Execute a git command in repo_path and return stdout."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_path), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except FileNotFoundError as exc:
        raise GitError("The 'git' executable was not found in PATH.") from exc

    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        raise GitError(f"git {' '.join(args)} failed: {detail}")
    return proc.stdout


def ensure_git_repo(repo_path: Path) -> Path:
    """Verify repo_path is inside a git repository and return its root path."""
    if not repo_path.exists():
        raise GitError(f"Repository path does not exist: {repo_path}")
    top = _run_git(repo_path, ["rev-parse", "--show-toplevel"]).strip()
    if not top:
        raise GitError(f"Not a git repository: {repo_path}")
    return Path(top)


def verify_ref(repo_path: Path, ref: str) -> str:
    """Verify a git tag or ref resolves to a commit and return its full SHA."""
    try:
        sha = _run_git(repo_path, ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"]).strip()
    except GitError as exc:
        raise GitError(f"Invalid or unknown git tag/ref: '{ref}'") from exc
    if not sha:
        raise GitError(f"Invalid or unknown git tag/ref: '{ref}'")
    return sha


def resolve_previous_tag(repo_path: Path, to_tag: str) -> str:
    """Find the most recent tag reachable before to_tag."""
    verify_ref(repo_path, to_tag)
    try:
        prev = _run_git(repo_path, ["describe", "--tags", "--abbrev=0", f"{to_tag}^"]).strip()
    except GitError as exc:
        raise GitError(
            f"Could not find a previous tag before '{to_tag}'. Specify --from explicitly."
        ) from exc
    if not prev:
        raise GitError(f"No previous tag found before '{to_tag}'.")
    return prev


def read_commits(
    repo_path: Path,
    from_tag: str,
    to_tag: str,
    *,
    first_parent: bool = False,
) -> list[CommitInfo]:
    """Read commits between from_tag (exclusive) and to_tag (inclusive)."""
    ensure_git_repo(repo_path)
    verify_ref(repo_path, from_tag)
    verify_ref(repo_path, to_tag)

    fmt = FIELD_SEP.join(["%H", "%h", "%P", "%an", "%aI", "%s", "%b"]) + RECORD_SEP
    args = ["log", f"{from_tag}..{to_tag}", f"--format={fmt}"]
    if first_parent:
        args.append("--first-parent")

    raw = _run_git(repo_path, args)
    commits: list[CommitInfo] = []
    for record in raw.split(RECORD_SEP):
        cleaned = record.lstrip("\r\n")
        if not cleaned.strip():
            continue
        parts = cleaned.split(FIELD_SEP, 6)
        if len(parts) < 6:
            continue
        while len(parts) < 7:
            parts.append("")
        sha, short_sha, parents_raw, author, date, subject, body = parts
        commits.append(
            CommitInfo(
                sha=sha.strip(),
                short_sha=short_sha.strip(),
                parents=[p for p in parents_raw.strip().split() if p],
                author=author.strip(),
                date=date.strip(),
                subject=subject.strip(),
                body=body.strip(),
            )
        )
    return commits


def _split_merge_body(body: str) -> tuple[str | None, str]:
    """Extract the PR title (first non-empty line) and remaining body from a merge commit."""
    lines = [line.rstrip() for line in body.splitlines()]
    first_idx: int | None = None
    for idx, line in enumerate(lines):
        if line.strip():
            first_idx = idx
            break
    if first_idx is None:
        return None, ""
    title = lines[first_idx].strip()
    rest = "\n".join(lines[first_idx + 1 :]).strip()
    return title, rest


def extract_pr_from_commit(commit: CommitInfo) -> PullRequestInfo | None:
    """Extract merged PR metadata from a merge commit or squash-merge commit."""
    gh_match = _GITHUB_MERGE_RE.match(commit.subject)
    if gh_match:
        title, rest = _split_merge_body(commit.body)
        return PullRequestInfo(
            number=int(gh_match.group("number")),
            title=title,
            body=rest,
            merge_sha=commit.sha,
            source="merge_commit",
        )

    alt_match = _ALT_PR_MERGE_RE.match(commit.subject)
    if alt_match:
        return PullRequestInfo(
            number=int(alt_match.group("number")),
            title=alt_match.group("title").strip(),
            body=commit.body,
            merge_sha=commit.sha,
            source="merge_commit",
        )

    if not commit.is_merge:
        squash_match = _SQUASH_PR_RE.match(commit.subject)
        if squash_match:
            return PullRequestInfo(
                number=int(squash_match.group("number")),
                title=squash_match.group("title").strip(),
                body=commit.body,
                merge_sha=commit.sha,
                source="squash_merge",
            )

    return None


def extract_merged_prs(commits: list[CommitInfo]) -> list[PullRequestInfo]:
    """Extract all merged PR entries present in the commit list."""
    prs: list[PullRequestInfo] = []
    for commit in commits:
        pr = extract_pr_from_commit(commit)
        if pr is not None:
            prs.append(pr)
    return prs


def get_github_remote_slug(repo_path: Path) -> str | None:
    """Infer 'owner/repo' from the git 'origin' remote if hosted on GitHub."""
    try:
        remote_url = _run_git(repo_path, ["remote", "get-url", "origin"]).strip()
    except GitError:
        return None
    match = _GITHUB_REMOTE_RE.search(remote_url)
    return match.group("slug") if match else None


def _build_ssl_context() -> ssl.SSLContext:
    """Create an SSL context using certifi if installed, else system defaults."""
    try:
        import certifi  # type: ignore[import-not-found]

        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def enrich_prs_via_github(
    prs: list[PullRequestInfo],
    repo_slug: str,
    token: str | None = None,
    timeout: int = 15,
) -> list[PullRequestInfo]:
    """Populate missing PR titles from the GitHub REST API, failing softly on error."""
    if not any(pr.title is None for pr in prs):
        return prs

    auth_token = token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    ctx = _build_ssl_context()
    enriched: list[PullRequestInfo] = []

    for pr in prs:
        if pr.title is not None:
            enriched.append(pr)
            continue

        url = f"https://api.github.com/repos/{repo_slug}/pulls/{pr.number}"
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "xai-release-notes-cli/0.1.0",
        }
        if auth_token:
            headers["Authorization"] = f"Bearer {auth_token}"

        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            fetched_title = (data.get("title") or "").strip() or None
            fetched_body = (data.get("body") or "").strip()
            enriched.append(
                PullRequestInfo(
                    number=pr.number,
                    title=fetched_title,
                    body=pr.body or fetched_body,
                    merge_sha=pr.merge_sha,
                    source="github_api" if fetched_title else pr.source,
                )
            )
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            print(
                f"Warning: could not fetch PR #{pr.number} title from GitHub: {exc}",
                file=sys.stderr,
            )
            enriched.append(pr)

    return enriched
