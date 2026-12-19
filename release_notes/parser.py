"""Conventional commit parsing and change grouping."""

from __future__ import annotations

import re
from dataclasses import dataclass

from .models import CommitInfo, GroupedChanges, PullRequestInfo, ReleaseItem

_CONVENTIONAL_HEADER_RE = re.compile(
    r"^(?P<type>[A-Za-z][A-Za-z0-9_-]*)"
    r"(?:\((?P<scope>[^()\r\n]+)\))?"
    r"(?P<bang>!)?"
    r":\s*(?P<desc>.+)$"
)
_BREAKING_FOOTER_RE = re.compile(
    r"^(?:BREAKING CHANGE|BREAKING-CHANGE):\s*(?P<note>.+)$"
)
_TRAILER_LINE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*:\s+.+$")

_GROUP_MAP = {
    "feat": "feat",
    "fix": "fix",
    "perf": "perf",
}

_ID_PREFIXES = {
    "breaking": "B",
    "feat": "F",
    "fix": "X",
    "perf": "P",
    "other": "O",
}


@dataclass(frozen=True)
class ParsedMessage:
    """Parsed conventional commit attributes from a commit or PR title."""

    raw_type: str | None
    scope: str | None
    description: str
    is_breaking: bool
    breaking_note: str | None


def extract_breaking_note(body: str) -> str | None:
    """Extract the BREAKING CHANGE footer text from a commit or PR body, if present."""
    if not body:
        return None

    lines = body.splitlines()
    captured: list[str] = []
    in_breaking = False

    for line in lines:
        stripped = line.strip()
        if not in_breaking:
            match = _BREAKING_FOOTER_RE.match(stripped)
            if match:
                in_breaking = True
                captured.append(match.group("note").strip())
            continue

        if not stripped:
            # Blank line ends the breaking-change paragraph.
            break
        if _TRAILER_LINE_RE.match(stripped) and not line.startswith((" ", "\t")):
            break
        captured.append(stripped)

    if not captured:
        return None
    return " ".join(part for part in captured if part).strip() or None


def parse_conventional_message(subject: str, body: str = "") -> ParsedMessage:
    """Parse a commit subject or PR title and body according to Conventional Commits."""
    cleaned_subject = subject.strip()
    breaking_note = extract_breaking_note(body)
    match = _CONVENTIONAL_HEADER_RE.match(cleaned_subject)

    if not match:
        return ParsedMessage(
            raw_type=None,
            scope=None,
            description=cleaned_subject,
            is_breaking=breaking_note is not None,
            breaking_note=breaking_note,
        )

    raw_type = match.group("type").strip().lower()
    scope_raw = match.group("scope")
    scope = scope_raw.strip() if scope_raw else None
    has_bang = bool(match.group("bang"))
    desc = match.group("desc").strip()
    is_breaking = has_bang or (breaking_note is not None) or (raw_type == "breaking")

    return ParsedMessage(
        raw_type=raw_type,
        scope=scope,
        description=desc,
        is_breaking=is_breaking,
        breaking_note=breaking_note,
    )


def classify_group(parsed: ParsedMessage) -> str:
    """Map a parsed commit/PR message to breaking, feat, fix, perf, or other."""
    if parsed.is_breaking or parsed.raw_type == "breaking":
        return "breaking"
    if parsed.raw_type in _GROUP_MAP:
        return _GROUP_MAP[parsed.raw_type]
    return "other"


def _merge_unique(target: list, values: list) -> None:
    """Append items from values into target while preserving insertion order."""
    for value in values:
        if value not in target:
            target.append(value)


def _add_or_merge_item(
    buckets: dict[str, list[ReleaseItem]],
    dedup_index: dict[tuple[str, str, str], ReleaseItem],
    *,
    group: str,
    parsed: ParsedMessage,
    body: str,
    commits: list[str],
    prs: list[int],
    authors: list[str],
    source_title: str,
) -> None:
    """Insert a parsed item into its bucket, deduplicating identical normalized titles."""
    key = (
        group,
        (parsed.scope or "").strip().lower(),
        parsed.description.strip().lower(),
    )
    existing = dedup_index.get(key)
    if existing is not None:
        _merge_unique(existing.commits, commits)
        _merge_unique(existing.prs, prs)
        _merge_unique(existing.authors, authors)
        _merge_unique(existing.source_titles, [source_title])
        if not existing.breaking_note and parsed.breaking_note:
            existing.breaking_note = parsed.breaking_note
        if not existing.body and body:
            existing.body = body
        return

    item = ReleaseItem(
        item_id="",
        group=group,
        original_type=parsed.raw_type,
        scope=parsed.scope,
        description=parsed.description,
        body=body,
        is_breaking=parsed.is_breaking,
        breaking_note=parsed.breaking_note,
        commits=list(dict.fromkeys(commits)),
        prs=list(dict.fromkeys(prs)),
        authors=list(dict.fromkeys(a for a in authors if a)),
        source_titles=[source_title],
    )
    dedup_index[key] = item
    buckets[group].append(item)


def group_changes(
    from_tag: str,
    to_tag: str,
    commits: list[CommitInfo],
    merged_prs: list[PullRequestInfo],
) -> GroupedChanges:
    """Group commits and merged PR titles into breaking, feat, fix, perf, and other."""
    buckets: dict[str, list[ReleaseItem]] = {
        "breaking": [],
        "feat": [],
        "fix": [],
        "perf": [],
        "other": [],
    }
    dedup_index: dict[tuple[str, str, str], ReleaseItem] = {}

    commit_by_sha = {c.sha: c for c in commits}
    pr_by_sha = {pr.merge_sha: pr for pr in merged_prs}

    # Process non-merge commits first (including squash-merged PR commits).
    for commit in commits:
        if commit.is_merge:
            continue

        linked_pr = pr_by_sha.get(commit.sha)
        if linked_pr is not None and linked_pr.source == "squash_merge" and linked_pr.title:
            subject = linked_pr.title
            pr_nums = [linked_pr.number]
        else:
            subject = commit.subject
            pr_nums = []

        parsed = parse_conventional_message(subject, commit.body)
        group = classify_group(parsed)
        _add_or_merge_item(
            buckets,
            dedup_index,
            group=group,
            parsed=parsed,
            body=commit.body,
            commits=[commit.short_sha],
            prs=pr_nums,
            authors=[commit.author],
            source_title=commit.subject,
        )

    # Process merge-commit PR titles (e.g. GitHub "Merge pull request #123" + PR title).
    for pr in merged_prs:
        if pr.source == "squash_merge" or not pr.title:
            continue
        merge_commit = commit_by_sha.get(pr.merge_sha)
        short_sha = merge_commit.short_sha if merge_commit else pr.merge_sha[:7]
        author = merge_commit.author if merge_commit else ""
        parsed = parse_conventional_message(pr.title, pr.body)
        group = classify_group(parsed)

        _add_or_merge_item(
            buckets,
            dedup_index,
            group=group,
            parsed=parsed,
            body=pr.body,
            commits=[short_sha] if short_sha else [],
            prs=[pr.number],
            authors=[author] if author else [],
            source_title=pr.title,
        )

    # Assign deterministic item IDs per group.
    for group_name, items in buckets.items():
        prefix = _ID_PREFIXES[group_name]
        for idx, item in enumerate(items, start=1):
            item.item_id = f"{prefix}{idx}"

    return GroupedChanges(
        from_tag=from_tag,
        to_tag=to_tag,
        breaking=buckets["breaking"],
        feat=buckets["feat"],
        fix=buckets["fix"],
        perf=buckets["perf"],
        other=buckets["other"],
        total_commits=len(commits),
        total_prs=len(merged_prs),
    )
