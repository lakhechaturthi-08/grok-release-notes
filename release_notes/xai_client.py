"""xAI API client and offline mock synthesizer for drafting release notes."""

from __future__ import annotations

import json
import re
import ssl
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any

from .models import (
    DraftedNoteItem,
    GroupedChanges,
    MigrationWarning,
    ReleaseItem,
    ReleaseNotesResult,
)

DEFAULT_XAI_BASE_URL = "https://api.x.ai/v1"
DEFAULT_XAI_MODEL = "grok-4.7"

_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*\n?(.*?)\n?```$", re.DOTALL | re.IGNORECASE)
_RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}
_SECTION_ORDER = ("breaking", "feat", "fix", "perf")


class XAIError(RuntimeError):
    """Raised when calling or parsing a response from the xAI API fails."""


def _utc_timestamp() -> str:
    """Return the current UTC time in ISO-8601 format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _build_ssl_context() -> ssl.SSLContext:
    """Create an SSL context using certifi if installed, else system defaults."""
    try:
        import certifi  # type: ignore[import-not-found]

        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def _clean_sentence(text: str) -> str:
    """Capitalize the first character of a release item description cleanly."""
    stripped = text.strip()
    if not stripped:
        return ""
    if stripped[0].islower():
        return stripped[0].upper() + stripped[1:]
    return stripped


def _serialize_item_for_prompt(item: ReleaseItem) -> dict[str, Any]:
    """Convert a ReleaseItem into a compact JSON payload for the LLM."""
    payload: dict[str, Any] = {
        "item_id": item.item_id,
        "group": item.group,
        "description": item.description,
        "commits": item.commits,
        "prs": item.prs,
    }
    if item.scope:
        payload["scope"] = item.scope
    if item.original_type:
        payload["original_type"] = item.original_type
    if item.breaking_note:
        payload["breaking_note"] = item.breaking_note
    if item.body:
        payload["body"] = item.body[:1000]
    return payload


def build_prompt_payload(
    grouped: GroupedChanges,
    *,
    include_other: bool = False,
) -> tuple[str, str]:
    """Construct the system and user prompts for xAI release note generation."""
    system_prompt = (
        "You are an expert developer-relations technical writer drafting user-facing "
        "software release notes and upgrade migration warnings from git commits and "
        "merged pull requests.\n"
        "Rules:\n"
        "1. Write clear, accurate, user-facing prose (avoid internal-only jargon).\n"
        "2. Preserve technical accuracy; NEVER invent features, fixes, commits, or PR numbers.\n"
        "3. Return ONLY a valid JSON object matching this exact schema:\n"
        "{\n"
        '  "summary": "1-3 sentence overview of the release for end users.",\n'
        '  "highlights": ["Up to 5 short highlight bullets"],\n'
        '  "migration_warnings": [\n'
        "    {\n"
        '      "title": "Short warning title",\n'
        '      "impact": "What changed and who is affected",\n'
        '      "action_required": "Exact steps users need to take when upgrading",\n'
        '      "related_items": ["B1"]\n'
        "    }\n"
        "  ],\n"
        '  "sections": {\n'
        '    "breaking": [{"item_id": "B1", "summary": "User-facing breaking change note"}],\n'
        '    "feat": [{"item_id": "F1", "summary": "User-facing feature note"}],\n'
        '    "fix": [{"item_id": "X1", "summary": "User-facing bug fix note"}],\n'
        '    "perf": [{"item_id": "P1", "summary": "User-facing performance note"}]\n'
        "  }\n"
        "}\n"
        "4. Include every provided item_id in its corresponding section. "
        "If there are no breaking changes or upgrade risks, return migration_warnings as []."
    )

    input_data: dict[str, Any] = {
        "from_tag": grouped.from_tag,
        "to_tag": grouped.to_tag,
        "groups": {
            name: [_serialize_item_for_prompt(item) for item in items]
            for name, items in grouped.groups_dict().items()
        },
    }
    if include_other and grouped.other:
        input_data["other_context"] = [
            _serialize_item_for_prompt(item) for item in grouped.other[:25]
        ]

    user_prompt = (
        f"Draft release notes for {grouped.from_tag} -> {grouped.to_tag} "
        f"from the following grouped git changes:\n\n"
        f"{json.dumps(input_data, indent=2, ensure_ascii=False)}"
    )
    return system_prompt, user_prompt


def _parse_json_response(raw_text: str) -> dict[str, Any]:
    """Parse JSON returned by the model, stripping optional markdown code fences."""
    cleaned = raw_text.strip()
    fence_match = _CODE_FENCE_RE.match(cleaned)
    if fence_match:
        cleaned = fence_match.group(1).strip()

    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise XAIError(f"xAI API returned invalid JSON content: {exc}") from exc

    if not isinstance(parsed, dict):
        raise XAIError("xAI API response JSON must be an object.")
    return parsed


def _extract_message_content(api_response: dict[str, Any]) -> str:
    """Extract the assistant message text from a /chat/completions response."""
    choices = api_response.get("choices")
    if not isinstance(choices, list) or not choices:
        raise XAIError("xAI API response did not contain any choices.")

    first = choices[0]
    if not isinstance(first, dict):
        raise XAIError("Unexpected choice structure in xAI API response.")

    message = first.get("message")
    if not isinstance(message, dict):
        raise XAIError("Missing 'message' field in xAI API response choice.")

    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and part.get("type") in (None, "text", "output_text")
        ]
        joined = "".join(parts).strip()
        if joined:
            return joined

    raise XAIError("xAI API response message had empty or unsupported content.")


def _compute_stats(grouped: GroupedChanges) -> dict[str, int]:
    """Build deterministic summary counts from grouped git changes."""
    return {
        "total_commits": grouped.total_commits,
        "total_prs": grouped.total_prs,
        "breaking": len(grouped.breaking),
        "feat": len(grouped.feat),
        "fix": len(grouped.fix),
        "perf": len(grouped.perf),
        "other": len(grouped.other),
    }


def merge_llm_payload(
    grouped: GroupedChanges,
    llm_payload: dict[str, Any],
    *,
    model: str,
    mock: bool,
) -> ReleaseNotesResult:
    """Merge LLM-drafted prose with authoritative git references into ReleaseNotesResult."""
    llm_sections = llm_payload.get("sections")
    if not isinstance(llm_sections, dict):
        llm_sections = {}

    drafted_text_by_id: dict[str, str] = {}
    for section_name in _SECTION_ORDER:
        entries = llm_sections.get(section_name)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            item_id = str(entry.get("item_id") or "").strip()
            summary = str(entry.get("summary") or "").strip()
            if item_id and summary:
                drafted_text_by_id[item_id] = summary

    sections: dict[str, list[DraftedNoteItem]] = {}
    for section_name, items in grouped.groups_dict().items():
        sections[section_name] = [
            DraftedNoteItem(
                item_id=item.item_id,
                scope=item.scope,
                summary=drafted_text_by_id.get(item.item_id, _clean_sentence(item.description)),
                commits=list(item.commits),
                prs=list(item.prs),
                original_type=item.original_type,
                breaking_note=item.breaking_note,
            )
            for item in items
        ]

    raw_warnings = llm_payload.get("migration_warnings")
    migration_warnings: list[MigrationWarning] = []
    if isinstance(raw_warnings, list):
        for warning in raw_warnings:
            if not isinstance(warning, dict):
                continue
            title = str(warning.get("title") or "").strip()
            impact = str(warning.get("impact") or "").strip()
            action = str(warning.get("action_required") or "").strip()
            related_raw = warning.get("related_items")
            related = (
                [str(r).strip() for r in related_raw if str(r).strip()]
                if isinstance(related_raw, list)
                else []
            )
            if title or impact or action:
                migration_warnings.append(
                    MigrationWarning(
                        title=title or "Migration Required",
                        impact=impact or "Review breaking changes before upgrading.",
                        action_required=action or "Update affected configuration or call sites.",
                        related_items=related,
                    )
                )

    raw_highlights = llm_payload.get("highlights")
    highlights = (
        [str(h).strip() for h in raw_highlights if str(h).strip()]
        if isinstance(raw_highlights, list)
        else []
    )

    summary = str(llm_payload.get("summary") or "").strip()
    if not summary:
        summary = _default_summary(grouped)

    return ReleaseNotesResult(
        from_tag=grouped.from_tag,
        to_tag=grouped.to_tag,
        generated_at=_utc_timestamp(),
        model=model,
        mock=mock,
        summary=summary,
        highlights=highlights,
        migration_warnings=migration_warnings,
        sections=sections,
        stats=_compute_stats(grouped),
    )


def _default_summary(grouped: GroupedChanges) -> str:
    """Create a concise release summary directly from grouped counts."""
    if not grouped.has_notable_changes():
        return (
            f"No user-facing changes (features, fixes, performance improvements, or breaking "
            f"changes) were found between {grouped.from_tag} and {grouped.to_tag}."
        )

    parts: list[str] = []
    counts = [
        (len(grouped.breaking), "breaking change", "breaking changes"),
        (len(grouped.feat), "feature", "features"),
        (len(grouped.perf), "performance improvement", "performance improvements"),
        (len(grouped.fix), "bug fix", "bug fixes"),
    ]
    for count, singular, plural in counts:
        if count:
            parts.append(f"{count} {singular if count == 1 else plural}")

    summary_list = ", ".join(parts)
    return (
        f"Release {grouped.to_tag} (compared to {grouped.from_tag}) includes {summary_list}."
    )


def _format_mock_user_facing(item: ReleaseItem) -> str:
    """Produce clean, readable user-facing text for offline --mock mode."""
    text = _clean_sentence(item.description)
    if text and text[-1] not in ".!?":
        text += "."
    return text


def draft_mock_release_notes(grouped: GroupedChanges) -> ReleaseNotesResult:
    """Generate deterministic release notes and migration warnings completely offline."""
    sections: dict[str, list[DraftedNoteItem]] = {}
    for section_name, items in grouped.groups_dict().items():
        sections[section_name] = [
            DraftedNoteItem(
                item_id=item.item_id,
                scope=item.scope,
                summary=_format_mock_user_facing(item),
                commits=list(item.commits),
                prs=list(item.prs),
                original_type=item.original_type,
                breaking_note=item.breaking_note,
            )
            for item in items
        ]

    migration_warnings: list[MigrationWarning] = []
    for item in grouped.breaking:
        scope_label = f"{item.scope}: " if item.scope else ""
        title = f"{scope_label}{_clean_sentence(item.description)}"
        impact = item.breaking_note or (
            f"Breaking behavior change introduced in {item.item_id}"
            + (f" ({item.scope})." if item.scope else ".")
        )
        action = (
            f"Apply migration guidance: {item.breaking_note}"
            if item.breaking_note
            else f"Review {item.item_id} and update callers or configuration for '{item.description}'."
        )
        refs = [item.item_id] + [f"#{pr}" for pr in item.prs] + list(item.commits)
        migration_warnings.append(
            MigrationWarning(
                title=title,
                impact=impact,
                action_required=action,
                related_items=refs,
            )
        )

    highlights: list[str] = []
    for item in [*grouped.breaking, *grouped.feat, *grouped.perf, *grouped.fix][:5]:
        prefix = f"[{item.scope}] " if item.scope else ""
        highlights.append(f"{prefix}{_clean_sentence(item.description)}")

    return ReleaseNotesResult(
        from_tag=grouped.from_tag,
        to_tag=grouped.to_tag,
        generated_at=_utc_timestamp(),
        model="mock-offline",
        mock=True,
        summary=_default_summary(grouped),
        highlights=highlights,
        migration_warnings=migration_warnings,
        sections=sections,
        stats=_compute_stats(grouped),
    )


def call_xai_chat_completions(
    *,
    api_key: str,
    model: str,
    base_url: str,
    system_prompt: str,
    user_prompt: str,
    timeout: int = 60,
    max_retries: int = 2,
) -> dict[str, Any]:
    """Call POST {base_url}/chat/completions on the xAI API and return parsed JSON."""
    if not api_key or not api_key.strip():
        raise XAIError("XAI_API_KEY is missing or empty.")

    endpoint = f"{base_url.rstrip('/')}/chat/completions"
    body = json.dumps(
        {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
        }
    ).encode("utf-8")

    headers = {
        "Authorization": f"Bearer {api_key.strip()}",
        "Content-Type": "application/json",
        "User-Agent": "xai-release-notes-cli/0.1.0",
    }
    ctx = _build_ssl_context()

    last_error: Exception | None = None
    for attempt in range(max_retries + 1):
        req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                raw_resp = resp.read().decode("utf-8")
            api_payload = json.loads(raw_resp)
            content = _extract_message_content(api_payload)
            return _parse_json_response(content)
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace").strip()
            if exc.code in (401, 403):
                raise XAIError(
                    f"xAI API authentication failed (HTTP {exc.code}). Check XAI_API_KEY."
                ) from exc
            if exc.code in _RETRYABLE_HTTP_CODES and attempt < max_retries:
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                delay = min(float(retry_after), 10.0) if (retry_after and retry_after.isdigit()) else float(2**attempt)
                time.sleep(delay)
                last_error = exc
                continue
            snippet = err_body[:400] if err_body else exc.reason
            raise XAIError(f"xAI API request failed (HTTP {exc.code}): {snippet}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            if attempt < max_retries:
                time.sleep(float(2**attempt))
                last_error = exc
                continue
            raise XAIError(f"Failed to reach xAI API at {endpoint}: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise XAIError(f"xAI API returned malformed HTTP JSON payload: {exc}") from exc

    raise XAIError(f"xAI API request failed after retries: {last_error}")


def draft_release_notes(
    grouped: GroupedChanges,
    *,
    mock: bool = False,
    api_key: str | None = None,
    model: str = DEFAULT_XAI_MODEL,
    base_url: str = DEFAULT_XAI_BASE_URL,
    timeout: int = 60,
    include_other: bool = False,
) -> ReleaseNotesResult:
    """Draft release notes and migration warnings via mock mode or the xAI API."""
    if mock:
        return draft_mock_release_notes(grouped)

    if not grouped.has_notable_changes() and not include_other:
        # Return clean empty release notes without making an unnecessary LLM call.
        return ReleaseNotesResult(
            from_tag=grouped.from_tag,
            to_tag=grouped.to_tag,
            generated_at=_utc_timestamp(),
            model=model,
            mock=False,
            summary=_default_summary(grouped),
            highlights=[],
            migration_warnings=[],
            sections={name: [] for name in _SECTION_ORDER},
            stats=_compute_stats(grouped),
        )

    system_prompt, user_prompt = build_prompt_payload(grouped, include_other=include_other)
    llm_payload = call_xai_chat_completions(
        api_key=api_key or "",
        model=model,
        base_url=base_url,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        timeout=timeout,
    )
    return merge_llm_payload(grouped, llm_payload, model=model, mock=False)
