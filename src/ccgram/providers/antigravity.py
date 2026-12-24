"""Google Antigravity CLI (agy) provider behind AgentProvider protocol.

Antigravity CLI is an AI coding agent surface with directory-scoped sessions,
JSONL transcript logs, custom step index / timestamp fields, and tool calls.

Transcript format:
  - Location: ``~/.gemini/antigravity-cli/brain/<conversation-id>/.system_generated/logs/transcript.jsonl``
  - Entries: ``{"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "...", "content": "..."}``
  - Assistant responses: ``{"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", ...}``
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import time
from typing import Any
from urllib.parse import unquote, urlparse

from ccgram.providers._jsonl import JsonlProvider
from ccgram.providers.base import (
    AgentMessage,
    MessageRole,
    PHASE_COMMENTARY,
    ProviderCapabilities,
    RESUME_ID_RE,
    ResumableSession,
    SessionStartEvent,
    StatusUpdate,
)
from ccgram.tool_format import format_tool_line

_TRANSCRIPT_MAX_AGE_SECS = 120.0
_MAX_CWD_SCAN_LINES = 30
_MAX_SUMMARY_PREVIEW_CHARS = 80
_TOOL_TIMESTAMP_PREFIX_RE = re.compile(
    r"^(?:Created At:[^\n]*\n)?(?:Completed At:[^\n]*\n)?"
)
_BRAILLE_SPINNER_RE = re.compile(r"^\s*[\u2801-\u28FF]+\s+(.+?)\s*$")
_ESC_CANCEL_FOOTER_RE = re.compile(r"(?i)^\s*─{3,}\s*esc to cancel\b")
_NON_TEXT_ENTRY_TYPES = frozenset({"generic", "system_message", "checkpoint"})

# Antigravity CLI known slash commands
_ANTIGRAVITY_BUILTINS: dict[str, str] = {
    "/about": "Show version info",
    "/agents": "Manage agent configurations",
    "/auth": "Manage authentication",
    "/bug": "Submit a bug report",
    "/chat": "Save, resume, list, or delete named sessions",
    "/clear": "Clear screen and chat context",
    "/commands": "Manage custom slash commands",
    "/compress": "Summarize chat context to save tokens",
    "/copy": "Copy last response to clipboard",
    "/directory": "Manage accessible directories",
    "/directories": "Manage accessible directories",
    "/docs": "Open full Antigravity CLI docs",
    "/editor": "Set editor preference",
    "/extensions": "Manage extensions",
    "/help": "Display available commands",
    "/hooks": "Manage hooks",
    "/ide": "Manage IDE integration",
    "/init": "Generate project context",
    "/mcp": "List MCP servers and tools",
    "/memory": "Show or manage project context",
    "/model": "Switch model mid-session",
    "/permissions": "Manage trust and permissions",
    "/plan": "Switch to plan mode",
    "/policies": "List active policies",
    "/privacy": "Display privacy notice",
    "/quit": "Exit Antigravity CLI",
    "/rewind": "Restart from an earlier message",
    "/settings": "View and edit settings",
    "/skills": "Enable, list, or reload agent skills",
    "/stats": "Show session statistics",
    "/theme": "Change theme",
    "/tools": "List accessible tools",
}

# Role mapping for Antigravity transcript entry types and sources
_ANTIGRAVITY_ROLE_MAP: dict[str, MessageRole] = {
    "user": "user",
    "user_input": "user",
    "user_explicit": "user",
    "user_implicit": "user",
    "planner_response": "assistant",
    "model": "assistant",
    "assistant": "assistant",
    "info": "assistant",
    "error": "assistant",
}

_METADATA_BLOCKS_RE = re.compile(
    r"<(ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|USER_INFORMATION|USER_RULES|SKILLS|PLUGINS|SUBAGENTS|MESSAGING|CONVERSATION_TRANSCRIPT|ARTIFACTS|SLASH_COMMANDS|GUIDELINES|COMMUNICATION_STYLE)>[\s\S]*?</\1>",
    re.IGNORECASE,
)
_TAG_WRAPPERS_RE = re.compile(r"</?USER_REQUEST>", re.IGNORECASE)


def _get_platform_executable_candidates() -> tuple[Path, ...]:
    home = Path.home()
    return (
        home / ".local" / "bin" / "agy",
        home / ".gemini" / "antigravity-cli" / "bin" / "agy",
        home / ".antigravity" / "bin" / "agy",
        Path("/usr/local/bin/agy"),
        Path("/opt/homebrew/bin/agy"),
        Path("/usr/bin/agy"),
        home / ".local" / "bin" / "antigravity",
        home / ".gemini" / "antigravity-cli" / "bin" / "antigravity",
        home / ".antigravity" / "bin" / "antigravity",
        Path("/usr/local/bin/antigravity"),
        Path("/opt/homebrew/bin/antigravity"),
        Path("/usr/bin/antigravity"),
    )


def resolve_antigravity_executable() -> str:
    """Resolve Antigravity CLI executable using deterministic precedence."""
    override = os.environ.get("CCGRAM_ANTIGRAVITY_COMMAND", "").strip()
    if override:
        return override

    for name in ("agy", "antigravity"):
        which_path = shutil.which(name)
        if which_path:
            return name

    for candidate in _get_platform_executable_candidates():
        try:
            expanded = candidate.expanduser().resolve()
            if expanded.is_file() and os.access(expanded, os.X_OK):
                return str(expanded)
        except OSError:
            continue

    return "agy"


def get_antigravity_brain_dirs() -> list[Path]:
    """Return ordered list of existing Antigravity brain directories."""
    data_dir_override = os.environ.get("CCGRAM_ANTIGRAVITY_DATA_DIR", "").strip()
    if data_dir_override:
        try:
            path = Path(data_dir_override).expanduser().resolve()
        except OSError, ValueError:
            return []
        return [path] if path.is_dir() else []

    home = Path.home()
    candidates = (
        home / ".gemini" / "antigravity-cli" / "brain",
        home / ".antigravity" / "brain",
        home / ".config" / "antigravity" / "brain",
        home / ".local" / "share" / "antigravity" / "brain",
    )

    dirs: list[Path] = []
    for candidate in candidates:
        try:
            expanded = candidate.expanduser().resolve()
            if expanded.is_dir() and expanded not in dirs:
                dirs.append(expanded)
        except OSError:
            continue
    return dirs


def clean_antigravity_content(text: str) -> str:
    """Clean XML metadata wrappers and tags from Antigravity user input."""
    if not text:
        return ""
    match = re.search(r"<USER_REQUEST>(.*?)</USER_REQUEST>", text, re.DOTALL)
    if match:
        return match.group(1).strip()
    cleaned = _METADATA_BLOCKS_RE.sub("", text)
    cleaned = _TAG_WRAPPERS_RE.sub("", cleaned)
    return cleaned.strip()


def resolve_antigravity_role(entry: dict[str, Any]) -> MessageRole | None:
    """Resolve entry to MessageRole ('user' or 'assistant')."""
    entry_type = str(entry.get("type", "")).lower()
    if entry_type in _NON_TEXT_ENTRY_TYPES:
        return None
    source = str(entry.get("source", "")).lower()

    if entry_type in _ANTIGRAVITY_ROLE_MAP:
        return _ANTIGRAVITY_ROLE_MAP[entry_type]
    if source in _ANTIGRAVITY_ROLE_MAP:
        return _ANTIGRAVITY_ROLE_MAP[source]
    return None


def is_antigravity_user_entry(entry: dict[str, Any]) -> bool:
    """Return True if this entry represents a human turn."""
    return resolve_antigravity_role(entry) == "user"


def extract_antigravity_text(entry: dict[str, Any]) -> str:
    """Extract and format readable text from an Antigravity transcript entry."""
    role = resolve_antigravity_role(entry)
    content = entry.get("content", "")

    if isinstance(content, str):
        text = clean_antigravity_content(content) if role == "user" else content
    elif isinstance(content, list):
        fragments: list[str] = []
        for block in content:
            if isinstance(block, dict):
                btext = block.get("text")
                if isinstance(btext, str):
                    fragments.append(
                        clean_antigravity_content(btext) if role == "user" else btext
                    )
            elif isinstance(block, str):
                fragments.append(
                    clean_antigravity_content(block) if role == "user" else block
                )
        text = "".join(fragments)
    else:
        text = ""

    return text.strip()


_WORKSPACE_KEYS = frozenset({"cwd", "directorypath", "workspace", "directory"})


def _decode_workspace_path(value: str) -> str | None:
    """Decode one absolute workspace path or local ``file://`` URI."""
    candidate = value.strip().strip("[]")
    if candidate.startswith("file://"):
        parsed = urlparse(candidate)
        if parsed.scheme != "file" or parsed.netloc not in ("", "localhost"):
            return None
        candidate = unquote(parsed.path)
    if not candidate.startswith("/"):
        return None
    return candidate.rstrip("/\\") or "/"


def _extract_line_cwd_matches(line: str) -> list[str]:
    """Extract high-confidence workspace paths from one JSONL entry."""
    try:
        payload = json.loads(line)
    except json.JSONDecodeError:
        return []

    if not isinstance(payload, dict):
        return []

    results: list[str] = []
    for key, value in payload.items():
        if str(key).lower() not in _WORKSPACE_KEYS or not isinstance(value, str):
            continue
        decoded = _decode_workspace_path(value)
        if decoded and decoded not in results:
            results.append(decoded)
    return results


def _resolve_workspace_path(raw_path: str) -> str | None:
    try:
        return str(Path(raw_path).expanduser().resolve())
    except OSError, ValueError:
        return None


def _read_last_conversations(brain_dir: Path) -> dict[str, str]:
    """Return unambiguous exact workspace-to-conversation mappings."""
    cache_file = brain_dir.parent / "cache" / "last_conversations.json"
    try:
        payload = json.loads(cache_file.read_text(encoding="utf-8"))
    except OSError, json.JSONDecodeError, ValueError:
        return {}
    if not isinstance(payload, dict):
        return {}

    conversations: dict[str, str] = {}
    ambiguous_workspaces: set[str] = set()
    for raw_cwd, raw_session_id in payload.items():
        if not isinstance(raw_cwd, str) or not isinstance(raw_session_id, str):
            continue
        if RESUME_ID_RE.fullmatch(raw_session_id) is None:
            continue
        resolved_cwd = _resolve_workspace_path(raw_cwd)
        if resolved_cwd is None or resolved_cwd in ambiguous_workspaces:
            continue
        previous = conversations.get(resolved_cwd)
        if previous is not None and previous != raw_session_id:
            conversations.pop(resolved_cwd, None)
            ambiguous_workspaces.add(resolved_cwd)
            continue
        conversations[resolved_cwd] = raw_session_id
    return conversations


def _conversation_transcript(brain_dir: Path, session_id: str) -> Path:
    logs_dir = brain_dir / session_id / ".system_generated" / "logs"
    full_path = logs_dir / "transcript_full.jsonl"
    if full_path.is_file():
        return full_path
    return logs_dir / "transcript.jsonl"


def _parse_metadata_record(
    session_id: str, record: Any
) -> tuple[str, list[str], int | None] | None:
    if not isinstance(record, dict) or record.get("is_internal") is True:
        return None
    summary_obj = record.get("summary")
    if not isinstance(summary_obj, dict) or summary_obj.get("Internal") is True:
        return None
    title = str(summary_obj.get("Title") or "").strip()
    preview = str(summary_obj.get("Preview") or "").strip()
    label = " ".join((title or preview).split())
    if len(label) > _MAX_SUMMARY_PREVIEW_CHARS:
        label = label[: _MAX_SUMMARY_PREVIEW_CHARS - 1] + "…"
    if not label:
        label = session_id[:12]

    cwds: list[str] = []
    raw_uris = summary_obj.get("WorkspaceURIs")
    if isinstance(raw_uris, list):
        for uri in raw_uris:
            decoded = _decode_workspace_path(uri) if isinstance(uri, str) else None
            resolved = _resolve_workspace_path(decoded) if decoded else None
            if resolved and resolved not in cwds:
                cwds.append(resolved)

    num_steps = summary_obj.get("NumSteps")
    msg_count = num_steps if isinstance(num_steps, int) and num_steps >= 0 else None
    return label, cwds, msg_count


def _read_conversation_metadata(
    brain_dir: Path,
) -> dict[str, tuple[str, list[str], int | None]]:
    """Read ``cache/conversation_metadata.json`` -> ``{session_id: (summary, cwds, steps)}``."""
    meta_file = brain_dir.parent / "cache" / "conversation_metadata.json"
    try:
        payload = json.loads(meta_file.read_text(encoding="utf-8"))
    except OSError, json.JSONDecodeError, ValueError:
        return {}
    conversations = payload.get("conversations") if isinstance(payload, dict) else None
    if not isinstance(conversations, dict):
        return {}

    result: dict[str, tuple[str, list[str], int | None]] = {}
    for session_id, record in conversations.items():
        if (
            not isinstance(session_id, str)
            or RESUME_ID_RE.fullmatch(session_id) is None
        ):
            continue
        parsed = _parse_metadata_record(session_id, record)
        if parsed is not None:
            result[session_id] = parsed
    return result


def _read_antigravity_workspace_cwd(
    log_file: Path,
    *,
    target_cwd: str | None = None,
) -> str | None:
    """Read an exact workspace CWD from the transcript prefix."""
    resolved_target = _resolve_workspace_path(target_cwd) if target_cwd else None
    if target_cwd and resolved_target is None:
        return None

    try:
        with log_file.open(encoding="utf-8") as transcript:
            for index, line in enumerate(transcript):
                if index >= _MAX_CWD_SCAN_LINES:
                    break
                for raw_path in _extract_line_cwd_matches(line):
                    resolved_candidate = _resolve_workspace_path(raw_path)
                    if resolved_candidate is None:
                        continue
                    if resolved_target is not None:
                        if resolved_candidate == resolved_target:
                            return resolved_candidate
                        continue
                    if Path(resolved_candidate).is_dir():
                        return resolved_candidate
    except OSError:
        return None
    return None


def _match_antigravity_cwd(log_file: Path, target_cwd: str) -> bool:
    """Return whether the transcript declares exactly ``target_cwd``."""
    if not target_cwd:
        return True
    return _read_antigravity_workspace_cwd(log_file, target_cwd=target_cwd) is not None


def _collect_brain_candidates(
    brain_dir: Path, age_limit: float, now: float
) -> list[tuple[float, Path, str]]:
    """Collect valid transcript candidates from the brain directory."""
    candidates: list[tuple[float, Path, str]] = []
    if not brain_dir.is_dir():
        return candidates
    try:
        conversation_dirs = list(brain_dir.iterdir())
    except OSError:
        return candidates
    for conversation_dir in conversation_dirs:
        if not conversation_dir.is_dir():
            continue
        session_id = conversation_dir.name
        log_file = _conversation_transcript(brain_dir, session_id)
        if not log_file.is_file():
            continue
        try:
            mtime = log_file.stat().st_mtime
            if age_limit > 0 and now - mtime > age_limit:
                continue
            candidates.append((mtime, log_file, session_id))
        except OSError:
            continue
    return candidates


def _metadata_resumable_sessions(
    brain_dir: Path,
    resolved_cwd: str | None,
    seen_ids: set[str],
    metadata: dict[str, tuple[str, list[str], int | None]],
) -> list[tuple[float, ResumableSession]]:
    sessions: list[tuple[float, ResumableSession]] = []
    for session_id, (summary, cwds, msg_count) in metadata.items():
        if session_id in seen_ids or not cwds:
            continue
        if resolved_cwd is not None:
            if resolved_cwd not in cwds:
                continue
            workspace_cwd = resolved_cwd
        else:
            workspace_cwd = next((c for c in cwds if Path(c).is_dir()), "")
            if not workspace_cwd:
                continue
        log_file = _conversation_transcript(brain_dir, session_id)
        try:
            mtime = log_file.stat().st_mtime
        except OSError:
            continue
        seen_ids.add(session_id)
        sessions.append(
            (
                mtime,
                ResumableSession(
                    session_id=session_id,
                    summary=summary,
                    cwd=workspace_cwd,
                    provider_name="antigravity",
                    mtime=mtime,
                    msg_count=msg_count,
                ),
            )
        )
    return sessions


def _cached_resumable_sessions(
    brain_dir: Path,
    resolved_cwd: str | None,
    seen_ids: set[str],
    metadata: dict[str, tuple[str, list[str], int | None]] | None = None,
) -> list[tuple[float, ResumableSession]]:
    sessions: list[tuple[float, ResumableSession]] = []
    for workspace_cwd, session_id in _read_last_conversations(brain_dir).items():
        if resolved_cwd is not None and workspace_cwd != resolved_cwd:
            continue
        if resolved_cwd is None and not Path(workspace_cwd).is_dir():
            continue
        log_file = _conversation_transcript(brain_dir, session_id)
        try:
            mtime = log_file.stat().st_mtime
        except OSError:
            continue
        if session_id in seen_ids:
            continue
        seen_ids.add(session_id)
        meta = metadata.get(session_id) if metadata else None
        sessions.append(
            (
                mtime,
                ResumableSession(
                    session_id=session_id,
                    summary=meta[0] if meta else session_id[:12],
                    cwd=workspace_cwd,
                    provider_name="antigravity",
                    mtime=mtime,
                    msg_count=meta[2] if meta else None,
                ),
            )
        )
    return sessions


def _metadata_transcript_candidate(
    brain_dirs: list[Path],
    resolved_cwd: str,
    age_limit: float,
    now: float,
) -> tuple[float, Path, str] | None:
    candidates: list[tuple[float, Path, str]] = []
    for brain_dir in brain_dirs:
        for session_id, (_summary, cwds, _steps) in _read_conversation_metadata(
            brain_dir
        ).items():
            if resolved_cwd not in cwds:
                continue
            log_file = _conversation_transcript(brain_dir, session_id)
            try:
                mtime = log_file.stat().st_mtime
            except OSError:
                continue
            if age_limit > 0 and now - mtime > age_limit:
                continue
            candidates.append((mtime, log_file, session_id))
    if not candidates:
        return None
    candidates.sort(reverse=True)
    return candidates[0]


def _mapped_transcript_candidate(
    brain_dirs: list[Path],
    resolved_cwd: str,
    age_limit: float,
    now: float,
) -> tuple[bool, tuple[float, Path, str] | None]:
    candidates: list[tuple[float, Path, str]] = []
    for brain_dir in brain_dirs:
        session_id = _read_last_conversations(brain_dir).get(resolved_cwd)
        if session_id is None:
            continue
        log_file = _conversation_transcript(brain_dir, session_id)
        try:
            mtime = log_file.stat().st_mtime
        except OSError:
            continue
        if age_limit > 0 and now - mtime > age_limit:
            continue
        candidates.append((mtime, log_file, session_id))
    return len(candidates) > 1, candidates[0] if len(candidates) == 1 else None


def _shorten_path_for_cwd(path_value: str, cwd: str | None) -> str:
    if not path_value:
        return ""
    if cwd:
        prefix = cwd.rstrip("/") + "/"
        if path_value.startswith(prefix):
            return path_value[len(prefix) :]
    home = str(Path.home())
    if path_value.startswith(home + "/"):
        return "~" + path_value[len(home) :]
    return path_value


def _format_file_tool_summary(
    tool_name: str, args: dict[str, Any], cwd: str | None
) -> str:
    raw_path = args.get("Path")
    if not isinstance(raw_path, str) or not raw_path:
        return ""
    short = _shorten_path_for_cwd(raw_path, cwd)
    if tool_name != "read_file":
        return short
    start, end = args.get("StartLine"), args.get("EndLine")
    if isinstance(start, int) and isinstance(end, int):
        return f"{short}:{start}-{end}"
    return f"{short}:{start}+" if isinstance(start, int) else short


def _format_steps_summary(args: dict[str, Any]) -> str:
    steps = args.get("steps")
    if not isinstance(steps, list) or not steps:
        return ""
    for step in steps:
        if isinstance(step, dict) and step.get("status") == "in_progress":
            title = step.get("title")
            if isinstance(title, str) and title:
                return title
    done = sum(1 for s in steps if isinstance(s, dict) and s.get("status") == "done")
    return f"{done}/{len(steps)} done"


def _format_mcp_summary(args: dict[str, Any]) -> str:
    server, tool = args.get("ServerName"), args.get("ToolName")
    if isinstance(server, str) and isinstance(tool, str):
        return f"{server}.{tool}"
    return str(tool or server or "")


def _format_schedule_summary(args: dict[str, Any]) -> str:
    cron = args.get("CronExpression")
    if isinstance(cron, str) and cron:
        return cron
    dur = args.get("DurationSeconds")
    if isinstance(dur, (int, float)):
        return f"{dur}s"
    prompt = args.get("Prompt")
    return prompt if isinstance(prompt, str) else ""


def _format_question_summary(args: dict[str, Any]) -> str:
    questions = args.get("questions")
    if isinstance(questions, list) and questions and isinstance(questions[0], dict):
        q = questions[0].get("question")
        if isinstance(q, str):
            return q
    return ""


def _first_str_arg(args: dict[str, Any], *keys: str) -> str:
    for key in keys:
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return ""


def _decode_arg(value: Any) -> Any:
    """Undo the JSON encoding agy applies to each argument in its full log."""
    if not isinstance(value, str) or not value.startswith(('"', "[", "{")):
        return value
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        # Long arguments are cut off mid-string, closing quote included.
        return value.lstrip('"').replace("\\n", "\n").replace('\\"', '"')


def _format_antigravity_tool_summary(tool_name: str, args: Any, cwd: str | None) -> str:
    """Build a compact argument summary for an Antigravity CLI tool call."""
    if not isinstance(args, dict) or not args:
        return ""
    args = {key: _decode_arg(value) for key, value in args.items()}
    lower = tool_name.lower()
    if lower in {"read_file", "edit_file", "write_file"}:
        return _format_file_tool_summary(lower, args, cwd)
    dispatch = {
        "run_command": lambda a: _first_str_arg(a, "CommandLine", "toolSummary"),
        "search_web": lambda a: _first_str_arg(a, "query"),
        "call_mcp_tool": _format_mcp_summary,
        "invoke_subagent": lambda a: _first_str_arg(a, "Role", "TypeName"),
        "manage_task": lambda a: (
            f"{a.get('Action') or ''} {a.get('TaskId') or ''}".strip()
        ),
        "update_steps": _format_steps_summary,
        "ask_question": _format_question_summary,
        "schedule": _format_schedule_summary,
        "list_resources": lambda a: _first_str_arg(a, "Uri", "ServerName"),
        "read_resource": lambda a: _first_str_arg(a, "Uri", "ServerName"),
    }
    handler = dispatch.get(lower)
    if handler is not None:
        return handler(args)
    return next((v for v in args.values() if isinstance(v, str) and v.strip()), "")


def _tool_call_label(args: Any) -> str:
    """Return the agent's own one-line description of a tool call, if any."""
    if not isinstance(args, dict):
        return ""
    label = _decode_arg(args.get("toolSummary"))
    return label.strip() if isinstance(label, str) else ""


def _strip_tool_timestamp_header(text: str) -> str:
    """Strip Antigravity's ``Created At / Completed At`` prefix from GENERIC results."""
    return _TOOL_TIMESTAMP_PREFIX_RE.sub("", text, count=1).strip()


def _detect_antigravity_interactive(non_empty: list[str]) -> StatusUpdate | None:
    tail_3 = "\n".join(non_empty[-3:]).lower()
    tail_8 = "\n".join(non_empty[-8:]).lower()
    if (
        "do you trust the contents of this project?" in tail_8
        and "yes, i trust this folder" in tail_8
    ):
        return StatusUpdate(
            raw_text="\n".join(non_empty[-10:]),
            display_label="TrustPrompt",
            is_interactive=True,
            ui_type="TrustPrompt",
        )
    if "navigate" in tail_3 and "tab amend" in tail_3:
        return StatusUpdate(
            raw_text="\n".join(non_empty[-14:]),
            display_label="PermissionPrompt",
            is_interactive=True,
            ui_type="PermissionPrompt",
        )
    if "navigate" in tail_3 and "esc skip" in tail_3:
        return StatusUpdate(
            raw_text="\n".join(non_empty[-14:]),
            display_label="AskUserQuestion",
            is_interactive=True,
            ui_type="AskUserQuestion",
        )
    return None


def _parse_antigravity_tool_result(
    entry: dict[str, Any],
    entry_type: str,
    pending: dict[str, Any],
    timestamp: str,
) -> AgentMessage | None:
    explicit_id = (
        entry.get("tool_call_id") or entry.get("id") or entry.get("tool_name") or ""
    )
    tool_id = (
        str(explicit_id) if explicit_id else (next(iter(pending)) if pending else "")
    )
    tool_name = pending.pop(tool_id, None) if tool_id else None
    if not tool_name:
        tool_name = str(entry.get("tool_name") or "tool")
    content = entry.get("content", "")
    res_text = str(content) if content else ""
    if entry_type == "GENERIC" and res_text:
        res_text = _strip_tool_timestamp_header(res_text)
    if not res_text:
        return None
    return AgentMessage(
        text=res_text,
        role="assistant",
        content_type="tool_result",
        tool_name=tool_name,
        tool_use_id=tool_id or None,
        timestamp=timestamp or None,
    )


def _parse_antigravity_tool_calls(
    entry: dict[str, Any],
    pending: dict[str, Any],
    cwd: str | None,
    timestamp: str,
) -> list[AgentMessage]:
    tool_calls = entry.get("tool_calls")
    if not isinstance(tool_calls, list):
        return []
    step_index = entry.get("step_index")
    step_tag = step_index if isinstance(step_index, int) else "x"
    results: list[AgentMessage] = []
    for tc_idx, tc in enumerate(tool_calls):
        if not isinstance(tc, dict):
            continue
        explicit_tc_id = tc.get("id") or tc.get("tool_call_id")
        tool_id = (
            explicit_tc_id
            if isinstance(explicit_tc_id, str) and explicit_tc_id
            else f"agy-{step_tag}-{tc_idx}"
        )
        tool_name = str(tc.get("name") or "unknown")
        pending[tool_id] = tool_name
        summary = _format_antigravity_tool_summary(tool_name, tc.get("args"), cwd)
        results.append(
            AgentMessage(
                text=format_tool_line(tool_name, summary),
                role="assistant",
                content_type="tool_use",
                tool_name=tool_name,
                tool_use_id=tool_id,
                timestamp=timestamp or None,
                label=_tool_call_label(tc.get("args")),
            )
        )
    return results


class AntigravityProvider(JsonlProvider):
    """Provider for Google Antigravity CLI (agy)."""

    _CAPS = ProviderCapabilities(
        name="antigravity",
        launch_command="agy",
        supports_hook=True,
        hook_install_managed_by_ccgram=True,
        supports_resume=True,
        supports_resume_picker=True,
        supports_continue=True,
        supports_structured_transcript=True,
        supports_incremental_read=True,
        supports_status_snapshot=True,
        uses_pane_title=False,
        uses_pyte_status_parsing=False,
        builtin_commands=tuple(sorted(_ANTIGRAVITY_BUILTINS.keys())),
        supports_user_command_discovery=False,
        has_yolo_confirmation=True,
        names_session_on_first_prompt=True,
        tui_picker_commands=frozenset(
            {
                "agents",
                "auth",
                "chat",
                "editor",
                "extensions",
                "ide",
                "model",
                "privacy",
                "rewind",
                "settings",
                "theme",
            }
        ),
    )
    _BUILTINS = _ANTIGRAVITY_BUILTINS

    def make_launch_args(
        self,
        resume_id: str | None = None,
        use_continue: bool = False,
    ) -> str:
        """Build CLI launch arguments for Antigravity."""
        args: list[str] = []
        if resume_id:
            if not RESUME_ID_RE.match(resume_id):
                raise ValueError(f"Invalid resume_id: {resume_id!r}")
            args.append(f"--conversation {resume_id}")
        elif use_continue:
            args.append("--continue")

        return " ".join(args)

    def discover_resumable_sessions(
        self,
        *,
        cwd: str | None = None,
        limit: int | None = None,
    ) -> list[ResumableSession]:
        """Discover conversations with a verified project workspace."""
        resolved_cwd = _resolve_workspace_path(cwd) if cwd else None
        if cwd and resolved_cwd is None:
            return []

        candidates: list[tuple[float, ResumableSession]] = []
        seen_ids: set[str] = set()
        for brain_dir in get_antigravity_brain_dirs():
            metadata = _read_conversation_metadata(brain_dir)
            candidates.extend(
                _metadata_resumable_sessions(
                    brain_dir, resolved_cwd, seen_ids, metadata
                )
            )
            candidates.extend(
                _cached_resumable_sessions(brain_dir, resolved_cwd, seen_ids, metadata)
            )
            for mtime, log_file, session_id in _collect_brain_candidates(
                brain_dir, 0, time.time()
            ):
                if session_id in seen_ids:
                    continue
                workspace_cwd = _read_antigravity_workspace_cwd(
                    log_file,
                    target_cwd=resolved_cwd,
                )
                if workspace_cwd is None:
                    continue
                seen_ids.add(session_id)
                meta = metadata.get(session_id)
                candidates.append(
                    (
                        mtime,
                        ResumableSession(
                            session_id=session_id,
                            summary=meta[0] if meta else session_id[:12],
                            cwd=workspace_cwd,
                            provider_name="antigravity",
                            mtime=mtime,
                            msg_count=meta[2] if meta else None,
                        ),
                    )
                )

        candidates.sort(key=lambda item: item[0], reverse=True)
        sessions = [session for _, session in candidates]
        return sessions[:limit] if limit is not None else sessions

    def discover_transcript(
        self,
        cwd: str,
        window_key: str,
        *,
        max_age: float | None = None,
    ) -> SessionStartEvent | None:
        """Discover latest Antigravity CLI transcript on disk matching window."""
        resolved_cwd = _resolve_workspace_path(cwd) if cwd else None
        if resolved_cwd is None:
            return None

        brain_dirs = get_antigravity_brain_dirs()
        if not brain_dirs:
            return None

        age_limit = _TRANSCRIPT_MAX_AGE_SECS if max_age is None else max_age
        now = time.time()

        ambiguous_mapping, selected = _mapped_transcript_candidate(
            brain_dirs, resolved_cwd, age_limit, now
        )
        if ambiguous_mapping:
            return None
        if selected is None:
            selected = _metadata_transcript_candidate(
                brain_dirs, resolved_cwd, age_limit, now
            )
        if selected is None:
            candidates: list[tuple[float, Path, str]] = []
            for brain_dir in brain_dirs:
                candidates.extend(_collect_brain_candidates(brain_dir, age_limit, now))
            candidates.sort(reverse=True)
            selected = next(
                (
                    candidate
                    for candidate in candidates
                    if _match_antigravity_cwd(candidate[1], resolved_cwd)
                ),
                None,
            )
            if selected is None:
                return None

        _, latest_file, session_id = selected

        return SessionStartEvent(
            session_id=session_id,
            cwd=resolved_cwd,
            transcript_path=str(latest_file),
            window_key=window_key,
        )

    def session_title(self, session_id: str, transcript_path: str) -> str:
        """The conversation title, or its first prompt before it has one."""
        del transcript_path
        for brain_dir in get_antigravity_brain_dirs():
            record = _read_conversation_metadata(brain_dir).get(session_id)
            if record is not None:
                return record[0]
        return ""

    def has_output_since(self, transcript_path: str, offset: int) -> bool:
        """Check if any transcript output appeared after *offset*."""
        try:
            return os.path.getsize(transcript_path) > offset
        except OSError:
            return False

    def parse_terminal_status(
        self, pane_text: str, *, pane_title: str = ""
    ) -> StatusUpdate | None:
        """Parse Antigravity CLI terminal chrome for interactive prompts and spinner."""
        del pane_title
        if not pane_text:
            return None
        non_empty = [line.rstrip() for line in pane_text.splitlines() if line.strip()]
        if not non_empty:
            return None

        interactive = _detect_antigravity_interactive(non_empty)
        if interactive is not None:
            return interactive

        for line in reversed(non_empty[-12:]):
            match = _BRAILLE_SPINNER_RE.match(line)
            if match and (label := match.group(1).strip()):
                return StatusUpdate(raw_text=label, display_label=label)

        if any(_ESC_CANCEL_FOOTER_RE.match(line) for line in non_empty[-2:]):
            return StatusUpdate(raw_text="working", display_label="working")

        return None

    def build_status_snapshot(
        self,
        transcript_path: str,
        *,
        display_name: str = "",
        session_id: str = "",
        cwd: str = "",
    ) -> str | None:
        """Build status snapshot for Antigravity sessions."""
        size = (
            os.path.getsize(transcript_path) if os.path.exists(transcript_path) else 0
        )
        return (
            f"🌀 [{display_name}] Antigravity session active.\n"
            f"📁 `{cwd}`\n"
            f"📄 `{os.path.basename(transcript_path)}` ({size} bytes)\n"
            f"⭐ ID: `{session_id[:8]}`"
        )

    def parse_transcript_entries(
        self,
        entries: list[dict[str, Any]],
        pending_tools: dict[str, Any],
        cwd: str | None = None,
    ) -> tuple[list[AgentMessage], dict[str, Any]]:
        """Parse Antigravity JSONL entries into AgentMessages with tool tracking."""
        messages: list[AgentMessage] = []
        pending = dict(pending_tools)
        result_types = {
            "GENERIC",
            "RUN_COMMAND",
            "TOOL_RESULT",
            "EXECUTE_RESULT",
            "RESULT",
        }

        for entry in entries:
            entry_type = str(entry.get("type", "")).upper()
            timestamp = str(entry.get("created_at") or entry.get("timestamp") or "")

            if entry_type in result_types:
                result_msg = _parse_antigravity_tool_result(
                    entry, entry_type, pending, timestamp
                )
                if result_msg is not None:
                    messages.append(result_msg)
                continue

            role = resolve_antigravity_role(entry)
            if role is None:
                continue

            if role == "assistant":
                thinking = entry.get("thinking")
                if isinstance(thinking, str) and thinking.strip():
                    messages.append(
                        AgentMessage(
                            text=thinking.strip(),
                            role="assistant",
                            content_type="thinking",
                            timestamp=timestamp or None,
                        )
                    )

            text = extract_antigravity_text(entry)
            if text:
                messages.append(
                    AgentMessage(
                        text=text,
                        role=role,
                        content_type="text",
                        timestamp=timestamp or None,
                        # More tool calls follow this text: not the answer.
                        phase=(
                            PHASE_COMMENTARY
                            if role == "assistant" and entry.get("tool_calls")
                            else None
                        ),
                    )
                )
            if role == "assistant":
                # After the text: that is the order the agent produced them in.
                messages.extend(
                    _parse_antigravity_tool_calls(entry, pending, cwd, timestamp)
                )

        return messages, pending

    def is_user_transcript_entry(self, entry: dict[str, Any]) -> bool:
        """Return True if entry represents a user prompt."""
        return is_antigravity_user_entry(entry)

    def parse_history_entry(self, entry: dict[str, Any]) -> AgentMessage | None:
        """Parse a single entry for history display."""
        role = resolve_antigravity_role(entry)
        if not role:
            return None
        text = extract_antigravity_text(entry)
        if not text:
            return None
        timestamp = str(entry.get("created_at") or entry.get("timestamp") or "")
        return AgentMessage(
            text=text,
            role=role,
            content_type="text",
            timestamp=timestamp or None,
        )
