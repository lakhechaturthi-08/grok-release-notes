"""Data models for git commits, pull requests, grouped changes, and release notes."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class CommitInfo:
    """Represents a parsed commit from git log."""

    sha: str
    short_sha: str
    parents: list[str]
    author: str
    date: str
    subject: str
    body: str = ""

    @property
    def is_merge(self) -> bool:
        """Return True if the commit has more than one parent."""
        return len(self.parents) > 1


@dataclass(frozen=True)
class PullRequestInfo:
    """Represents a merged pull request extracted from git history or GitHub."""

    number: int
    title: str | None
    body: str
    merge_sha: str
    source: str


@dataclass
class ReleaseItem:
    """A normalized change entry belonging to one conventional group."""

    item_id: str
    group: str
    original_type: str | None
    scope: str | None
    description: str
    body: str = ""
    is_breaking: bool = False
    breaking_note: str | None = None
    commits: list[str] = field(default_factory=list)
    prs: list[int] = field(default_factory=list)
    authors: list[str] = field(default_factory=list)
    source_titles: list[str] = field(default_factory=list)


@dataclass
class GroupedChanges:
    """Commits and merged PR titles grouped by conventional commit category."""

    from_tag: str
    to_tag: str
    breaking: list[ReleaseItem] = field(default_factory=list)
    feat: list[ReleaseItem] = field(default_factory=list)
    fix: list[ReleaseItem] = field(default_factory=list)
    perf: list[ReleaseItem] = field(default_factory=list)
    other: list[ReleaseItem] = field(default_factory=list)
    total_commits: int = 0
    total_prs: int = 0

    def groups_dict(self) -> dict[str, list[ReleaseItem]]:
        """Return the four primary release-note groups in display order."""
        return {
            "breaking": self.breaking,
            "feat": self.feat,
            "fix": self.fix,
            "perf": self.perf,
        }

    def has_notable_changes(self) -> bool:
        """Return True if at least one item exists in breaking, feat, fix, or perf."""
        return any((self.breaking, self.feat, self.fix, self.perf))


@dataclass
class MigrationWarning:
    """A user-facing upgrade or breaking-change warning."""

    title: str
    impact: str
    action_required: str
    related_items: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dictionary."""
        return asdict(self)


@dataclass
class DraftedNoteItem:
    """A drafted user-facing release note entry with verified git references."""

    item_id: str
    scope: str | None
    summary: str
    commits: list[str] = field(default_factory=list)
    prs: list[int] = field(default_factory=list)
    original_type: str | None = None
    breaking_note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dictionary."""
        return asdict(self)


@dataclass
class ReleaseNotesResult:
    """Complete release notes output ready for Markdown or JSON rendering."""

    from_tag: str
    to_tag: str
    generated_at: str
    model: str
    mock: bool
    summary: str
    highlights: list[str] = field(default_factory=list)
    migration_warnings: list[MigrationWarning] = field(default_factory=list)
    sections: dict[str, list[DraftedNoteItem]] = field(default_factory=dict)
    stats: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the entire release notes result to a JSON-compatible dictionary."""
        return {
            "from_tag": self.from_tag,
            "to_tag": self.to_tag,
            "generated_at": self.generated_at,
            "model": self.model,
            "mock": self.mock,
            "summary": self.summary,
            "highlights": list(self.highlights),
            "migration_warnings": [w.to_dict() for w in self.migration_warnings],
            "sections": {
                key: [item.to_dict() for item in items]
                for key, items in self.sections.items()
            },
            "stats": dict(self.stats),
        }
