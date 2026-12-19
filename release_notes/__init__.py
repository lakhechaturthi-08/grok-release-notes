"""xAI-powered git release notes generator."""

from .models import (
    CommitInfo,
    DraftedNoteItem,
    GroupedChanges,
    MigrationWarning,
    PullRequestInfo,
    ReleaseItem,
    ReleaseNotesResult,
)

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "CommitInfo",
    "DraftedNoteItem",
    "GroupedChanges",
    "MigrationWarning",
    "PullRequestInfo",
    "ReleaseItem",
    "ReleaseNotesResult",
]
