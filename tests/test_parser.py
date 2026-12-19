"""Tests for conventional commit parsing, PR extraction, and grouping."""

from __future__ import annotations

import unittest

from release_notes.git_reader import extract_merged_prs
from release_notes.models import CommitInfo, PullRequestInfo
from release_notes.parser import classify_group, group_changes, parse_conventional_message


def _make_commit(
    sha: str,
    subject: str,
    body: str = "",
    *,
    parents: list[str] | None = None,
    author: str = "Alice",
) -> CommitInfo:
    return CommitInfo(
        sha=sha,
        short_sha=sha[:7],
        parents=parents or ["0000000"],
        author=author,
        date="2026-12-16T10:00:00Z",
        subject=subject,
        body=body,
    )


class ConventionalParserTests(unittest.TestCase):
    """Verify conventional commit and breaking-change parsing."""

    def test_parses_feat_fix_perf_and_scopes(self) -> None:
        feat = parse_conventional_message("feat(api): add batch import endpoint")
        self.assertEqual(feat.raw_type, "feat")
        self.assertEqual(feat.scope, "api")
        self.assertEqual(feat.description, "add batch import endpoint")
        self.assertFalse(feat.is_breaking)
        self.assertEqual(classify_group(feat), "feat")

        fix = parse_conventional_message("FIX: handle empty config file")
        self.assertEqual(fix.raw_type, "fix")
        self.assertIsNone(fix.scope)
        self.assertEqual(classify_group(fix), "fix")

        perf = parse_conventional_message("perf(db): cache prepared statements")
        self.assertEqual(classify_group(perf), "perf")

    def test_parses_breaking_bang_type_and_footer(self) -> None:
        bang = parse_conventional_message("feat(auth)!: drop legacy v1 tokens")
        self.assertTrue(bang.is_breaking)
        self.assertEqual(classify_group(bang), "breaking")

        direct = parse_conventional_message("breaking(cli): rename --out to --output")
        self.assertTrue(direct.is_breaking)
        self.assertEqual(classify_group(direct), "breaking")

        footer = parse_conventional_message(
            "refactor(config): simplify YAML schema",
            body=(
                "Cleans up legacy keys.\n\n"
                "BREAKING CHANGE: Replace `apiUrl` with `base_url`\n"
                "in your config file.\n\n"
                "Reviewed-by: Bob"
            ),
        )
        self.assertTrue(footer.is_breaking)
        self.assertEqual(
            footer.breaking_note,
            "Replace `apiUrl` with `base_url` in your config file.",
        )
        self.assertEqual(classify_group(footer), "breaking")

    def test_non_conventional_commit_goes_to_other(self) -> None:
        other = parse_conventional_message("Update dependencies")
        self.assertIsNone(other.raw_type)
        self.assertFalse(other.is_breaking)
        self.assertEqual(classify_group(other), "other")

    def test_extracts_and_deduplicates_commits_and_merged_prs(self) -> None:
        commits = [
            _make_commit(
                "1111111aaaa",
                "Merge pull request #42 from org/feat-oauth",
                body=(
                    "feat(auth)!: add OAuth2 PKCE login\n\n"
                    "BREAKING CHANGE: Legacy basic auth is disabled by default."
                ),
                parents=["0000000", "2222222"],
            ),
            _make_commit(
                "2222222bbbb",
                "feat(auth)!: add OAuth2 PKCE login",
                body="BREAKING CHANGE: Legacy basic auth is disabled by default.",
            ),
            _make_commit(
                "3333333cccc",
                "perf(parser): avoid regex recompilation (#43)",
            ),
            _make_commit(
                "4444444dddd",
                "fix(cli): exit non-zero on unknown tag",
            ),
            _make_commit(
                "5555555eeee",
                "chore: bump ruff",
            ),
        ]

        prs = extract_merged_prs(commits)
        self.assertEqual([p.number for p in prs], [42, 43])
        self.assertEqual(prs[0].title, "feat(auth)!: add OAuth2 PKCE login")
        self.assertEqual(prs[1].title, "perf(parser): avoid regex recompilation")

        grouped = group_changes("v1.0.0", "v1.1.0", commits, prs)
        self.assertEqual(len(grouped.breaking), 1)
        self.assertEqual(grouped.breaking[0].item_id, "B1")
        self.assertEqual(grouped.breaking[0].prs, [42])
        self.assertEqual(grouped.breaking[0].commits, ["2222222", "1111111"])
        self.assertEqual(
            grouped.breaking[0].breaking_note,
            "Legacy basic auth is disabled by default.",
        )

        self.assertEqual(len(grouped.perf), 1)
        self.assertEqual(grouped.perf[0].prs, [43])
        self.assertEqual(grouped.perf[0].commits, ["3333333"])

        self.assertEqual(len(grouped.fix), 1)
        self.assertEqual(grouped.fix[0].item_id, "X1")

        self.assertEqual(len(grouped.feat), 0)
        self.assertEqual(len(grouped.other), 1)

    def test_handles_azure_style_pr_merge(self) -> None:
        commit = _make_commit(
            "abcdef12345",
            "Merged PR 99: fix(net): retry transient DNS failures",
            parents=["p1", "p2"],
        )
        prs = extract_merged_prs([commit])
        self.assertEqual(len(prs), 1)
        self.assertEqual(
            prs[0],
            PullRequestInfo(
                number=99,
                title="fix(net): retry transient DNS failures",
                body="",
                merge_sha="abcdef12345",
                source="merge_commit",
            ),
        )


if __name__ == "__main__":
    unittest.main()
