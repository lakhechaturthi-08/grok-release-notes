"""Integration tests against real git repositories, CLI, and a mock xAI HTTP server."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

from release_notes.cli import main
from release_notes.git_reader import (
    GitError,
    enrich_prs_via_github,
    extract_merged_prs,
    read_commits,
    resolve_previous_tag,
)
from release_notes.models import PullRequestInfo


def _git(repo: Path, *args: str) -> str:
    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "Test User")
    env.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "Test User")
    env.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=True,
    )
    return proc.stdout.strip()


def _commit_file(repo: Path, filename: str, content: str, message: str) -> str:
    path = repo / filename
    path.write_text(content, encoding="utf-8")
    _git(repo, "add", filename)
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "--short", "HEAD")


def _clean_env(**overrides: str) -> dict[str, str]:
    """Return a copy of os.environ without XAI_* variables, preserving PATH."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("XAI_API_KEY", "XAI_MODEL", "XAI_BASE_URL")
    }
    env.update(overrides)
    return env


def _build_sample_repo(repo: Path) -> dict[str, str]:
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")

    _commit_file(repo, "README.md", "hello\n", "chore: initial commit")
    _git(repo, "tag", "v1.0.0")

    # Squash-merged PR commit
    feat_sha = _commit_file(
        repo,
        "feature.txt",
        "streaming\n",
        "feat(api): add streaming exports (#101)",
    )
    # Direct perf commit
    perf_sha = _commit_file(
        repo,
        "perf.txt",
        "fast\n",
        "perf(index): reduce memory allocation during scan",
    )
    # Direct fix commit
    fix_sha = _commit_file(
        repo,
        "fix.txt",
        "fixed\n",
        "fix(cli): preserve UTF-8 characters in Markdown output",
    )
    # Feature branch merged with --no-ff and GitHub-style merge PR message
    _git(repo, "checkout", "-b", "feat/drop-legacy-v1")
    _commit_file(repo, "legacy.txt", "removed\n", "wip: remove legacy endpoint")
    _git(repo, "checkout", "main")
    _git(
        repo,
        "merge",
        "--no-ff",
        "feat/drop-legacy-v1",
        "-m",
        (
            "Merge pull request #105 from acme/feat/drop-legacy-v1\n\n"
            "feat(api)!: remove deprecated /v1/export endpoint\n\n"
            "BREAKING CHANGE: Clients must migrate to /v2/export before upgrading."
        ),
    )
    merge_sha = _git(repo, "rev-parse", "--short", "HEAD")
    _git(repo, "tag", "v1.1.0")

    # Tag v1.1.1 with only non-notable chore commit
    _commit_file(repo, "docs.txt", "notes\n", "docs: update contributor guide")
    _git(repo, "tag", "v1.1.1")

    return {
        "feat_sha": feat_sha,
        "perf_sha": perf_sha,
        "fix_sha": fix_sha,
        "merge_sha": merge_sha,
    }


class GitAndCLITests(unittest.TestCase):
    """End-to-end tests using a real temporary git repository."""

    repo: Path
    shas: dict[str, str]
    _tmpdir: str

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmpdir = tempfile.mkdtemp()
        cls.repo = Path(cls._tmpdir)
        cls.shas = _build_sample_repo(cls.repo)

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls._tmpdir, ignore_errors=True)

    def test_reads_commits_and_mock_outputs_md_and_json(self) -> None:
        commits = read_commits(self.repo, "v1.0.0", "v1.1.0")
        self.assertEqual(len(commits), 5)
        prs = extract_merged_prs(commits)
        self.assertEqual({p.number for p in prs}, {101, 105})
        self.assertEqual(resolve_previous_tag(self.repo, "v1.1.0"), "v1.0.0")

        # Markdown output with --mock (no XAI_API_KEY needed)
        out_md = io.StringIO()
        err_md = io.StringIO()
        with mock.patch.dict(os.environ, _clean_env(), clear=True):
            with redirect_stdout(out_md), redirect_stderr(err_md):
                rc = main(["--repo", str(self.repo), "v1.0.0", "v1.1.0", "--mock", "--format", "md"])
        self.assertEqual(rc, 0, msg=err_md.getvalue())
        md_text = out_md.getvalue()
        self.assertIn("# Release Notes: `v1.0.0` -> `v1.1.0`", md_text)
        self.assertIn("## Migration Warnings", md_text)
        self.assertIn("Clients must migrate to /v2/export before upgrading.", md_text)
        self.assertIn("## Breaking Changes", md_text)
        self.assertIn("## Features", md_text)
        self.assertIn("#101", md_text)
        self.assertIn("#105", md_text)
        self.assertIn(self.shas["feat_sha"], md_text)
        self.assertIn("## Performance Improvements", md_text)
        self.assertIn("## Bug Fixes", md_text)

        # JSON output with --to auto-detecting previous tag and --output file
        with tempfile.TemporaryDirectory() as out_dir:
            json_path = Path(out_dir) / "nested" / "notes.json"
            out_json = io.StringIO()
            with mock.patch.dict(os.environ, _clean_env(), clear=True):
                with redirect_stdout(out_json):
                    rc_json = main(
                        [
                            "--repo",
                            str(self.repo),
                            "--to",
                            "v1.1.0",
                            "--mock",
                            "--format",
                            "json",
                            "--output",
                            str(json_path),
                        ]
                    )
            self.assertEqual(rc_json, 0)
            self.assertEqual(out_json.getvalue(), "")
            payload = json.loads(json_path.read_text(encoding="utf-8"))

        self.assertEqual(payload["from_tag"], "v1.0.0")
        self.assertEqual(payload["to_tag"], "v1.1.0")
        self.assertTrue(payload["mock"])
        self.assertEqual(payload["stats"]["breaking"], 1)
        self.assertEqual(payload["stats"]["feat"], 1)
        self.assertEqual(payload["stats"]["perf"], 1)
        self.assertEqual(payload["stats"]["fix"], 1)
        self.assertEqual(payload["sections"]["breaking"][0]["prs"], [105])
        self.assertEqual(payload["sections"]["feat"][0]["prs"], [101])
        self.assertEqual(len(payload["migration_warnings"]), 1)

    def test_empty_notable_range_omits_empty_sections(self) -> None:
        out_md = io.StringIO()
        with mock.patch.dict(os.environ, _clean_env(), clear=True):
            with redirect_stdout(out_md):
                rc = main(["--repo", str(self.repo), "v1.1.0", "v1.1.1", "--mock", "--format", "md"])
        self.assertEqual(rc, 0)
        text = out_md.getvalue()
        self.assertIn("No user-facing changes", text)
        self.assertNotIn("## Migration Warnings", text)
        self.assertNotIn("## Breaking Changes", text)
        self.assertNotIn("## Features", text)

    def test_missing_api_key_without_mock_fails_cleanly(self) -> None:
        err = io.StringIO()
        with mock.patch.dict(os.environ, _clean_env(), clear=True):
            with redirect_stderr(err):
                rc = main(["--repo", str(self.repo), "v1.0.0", "v1.1.0"])
        self.assertEqual(rc, 1)
        self.assertIn("XAI_API_KEY", err.getvalue())

    def test_unknown_tag_fails_with_clear_error(self) -> None:
        with self.assertRaises(GitError):
            read_commits(self.repo, "v1.0.0", "v9.9.9")

        err = io.StringIO()
        with redirect_stderr(err):
            rc = main(["--repo", str(self.repo), "v1.0.0", "v9.9.9", "--mock"])
        self.assertEqual(rc, 1)
        self.assertIn("v9.9.9", err.getvalue())

    def test_calls_xai_endpoint_with_retries_and_handles_auth_error(self) -> None:
        captured_requests: list[dict] = []
        attempt_counter = {"count": 0}
        auth_mode = {"fail_401": False}

        class FakeXAIHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                captured_requests.append(
                    {
                        "path": self.path,
                        "auth": self.headers.get("Authorization"),
                        "body": body,
                    }
                )
                if auth_mode["fail_401"]:
                    self.send_response(401)
                    self.end_headers()
                    self.wfile.write(b'{"error":"invalid_api_key"}')
                    return

                attempt_counter["count"] += 1
                if attempt_counter["count"] == 1:
                    self.send_response(429)
                    self.send_header("Retry-After", "0")
                    self.end_headers()
                    self.wfile.write(b'{"error":"rate_limited"}')
                    return

                llm_json = {
                    "summary": "Release v1.1.0 removes legacy v1 exports and adds streaming.",
                    "highlights": ["Streaming exports are now available in the API."],
                    "migration_warnings": [
                        {
                            "title": "Legacy /v1/export endpoint removed",
                            "impact": "Applications calling /v1/export will fail.",
                            "action_required": "Switch client calls to /v2/export.",
                            "related_items": ["B1"],
                        }
                    ],
                    "sections": {
                        "breaking": [
                            {
                                "item_id": "B1",
                                "summary": "Removed the deprecated `/v1/export` API endpoint.",
                            }
                        ],
                        "feat": [
                            {
                                "item_id": "F1",
                                "summary": "Added streaming export support for large datasets.",
                            }
                        ],
                        "fix": [
                            {
                                "item_id": "X1",
                                "summary": "Fixed UTF-8 preservation when rendering Markdown.",
                            }
                        ],
                        "perf": [
                            {
                                "item_id": "P1",
                                "summary": "Reduced memory allocations during index scanning.",
                            }
                        ],
                    },
                }
                response = {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": f"```json\n{json.dumps(llm_json)}\n```",
                            }
                        }
                    ]
                }
                raw = json.dumps(response).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

        server = HTTPServer(("127.0.0.1", 0), FakeXAIHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        try:
            port = server.server_address[1]
            stdout = io.StringIO()
            stderr = io.StringIO()
            with mock.patch.dict(
                os.environ, _clean_env(XAI_API_KEY="xai-test-key-123"), clear=True
            ):
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    rc = main(
                        [
                            "--repo",
                            str(self.repo),
                            "v1.0.0",
                            "v1.1.0",
                            "--base-url",
                            f"http://127.0.0.1:{port}/v1",
                            "--model",
                            "grok-4.7",
                            "--format",
                            "json",
                        ]
                    )

            self.assertEqual(rc, 0, msg=stderr.getvalue())
            self.assertEqual(len(captured_requests), 2)
            req = captured_requests[1]
            self.assertEqual(req["path"], "/v1/chat/completions")
            self.assertEqual(req["auth"], "Bearer xai-test-key-123")
            self.assertEqual(req["body"]["model"], "grok-4.7")
            self.assertEqual(req["body"]["response_format"], {"type": "json_object"})

            parsed = json.loads(stdout.getvalue())
            self.assertFalse(parsed["mock"])
            self.assertEqual(parsed["model"], "grok-4.7")
            self.assertEqual(
                parsed["sections"]["feat"][0]["summary"],
                "Added streaming export support for large datasets.",
            )
            self.assertEqual(parsed["sections"]["feat"][0]["prs"], [101])
            self.assertEqual(
                parsed["migration_warnings"][0]["action_required"],
                "Switch client calls to /v2/export.",
            )

            # Verify 401 returns exit code 1 with clear XAI_API_KEY message
            auth_mode["fail_401"] = True
            err_401 = io.StringIO()
            with mock.patch.dict(os.environ, _clean_env(XAI_API_KEY="bad-key"), clear=True):
                with redirect_stderr(err_401):
                    rc_401 = main(
                        [
                            "--repo",
                            str(self.repo),
                            "v1.0.0",
                            "v1.1.0",
                            "--base-url",
                            f"http://127.0.0.1:{port}/v1",
                        ]
                    )
            self.assertEqual(rc_401, 1)
            self.assertIn("XAI_API_KEY", err_401.getvalue())
        finally:
            server.shutdown()
            server.server_close()

    def test_github_enrichment_populates_missing_pr_title(self) -> None:
        prs = [
            PullRequestInfo(
                number=77,
                title=None,
                body="",
                merge_sha="abc1234",
                source="merge_commit",
            )
        ]

        class FakeResponse:
            def __enter__(self) -> FakeResponse:
                return self

            def __exit__(self, *args) -> None:
                return None

            def read(self) -> bytes:
                return json.dumps(
                    {"title": "feat(gh): enriched title", "body": "PR details"}
                ).encode("utf-8")

        with mock.patch("urllib.request.urlopen", return_value=FakeResponse()):
            enriched = enrich_prs_via_github(prs, "acme/demo", token="gh-token")
        self.assertEqual(enriched[0].title, "feat(gh): enriched title")
        self.assertEqual(enriched[0].source, "github_api")

    def test_module_cli_subprocess_execution(self) -> None:
        project_root = Path(__file__).resolve().parent.parent
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "release_notes",
                "--repo",
                str(self.repo),
                "v1.0.0",
                "v1.1.0",
                "--mock",
                "--format",
                "md",
            ],
            cwd=str(project_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("# Release Notes: `v1.0.0` -> `v1.1.0`", proc.stdout)
        self.assertIn("## Migration Warnings", proc.stdout)


if __name__ == "__main__":
    unittest.main()
