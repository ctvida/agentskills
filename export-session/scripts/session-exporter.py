#!/usr/bin/env python3
"""
Export Claude sessions to markdown with auto-generated summaries and tags.
"""

import argparse
import difflib
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional
import re

# Slash commands that are about the AI/harness itself rather than the thread topic.
# These are filtered out of exports so the conversation reads as a clean record
# of what was actually worked on.
_AI_META_COMMAND_RE = re.compile(
    r"^\s*/"
    r"(usage|context|cost|model|status|help|memory|permissions|reload[-_]?plugins"
    r"|plugin|settings|config|version|session|whoami|logout|login|doctor|bug"
    r"|tokens|billing|limits|quota|upgrade|account|profile|feedback|report"
    r"|history|debug|trace|reset|clear|exit|quit)"
    r"(\s|$)",
    re.IGNORECASE,
)

# A slash command typed by the user is stored as plain "/command args" text, but a
# harness meta-command (e.g. /model) is instead expanded into an XML-ish block whose
# <command-name> tag holds the actual command. Check that tag's content, not the raw
# text, or these commands slip past the regex above undetected.
_COMMAND_NAME_TAG_RE = re.compile(r"<command-name>\s*(.*?)\s*</command-name>", re.IGNORECASE | re.DOTALL)

# The output of a local (harness-handled) command, e.g. /model's confirmation
# message. Arrives as its own separate "user" turn immediately after the
# <command-name> turn, not as an assistant reply, so it needs its own skip.
_LOCAL_COMMAND_OUTPUT_RE = re.compile(r"^\s*<local-command-(?:stdout|stderr)>", re.IGNORECASE)


# agy retires model names (gemini-3.7-flash-medium went on 2026-10-12, which
# failed every export); `agy --model x` with a bad name lists the current ones.
DEFAULT_GEMINI = "gemini-4-hydrogen-low"  # from `agy models`, 2026-11-30

def is_ai_meta_command(text: str) -> bool:
    """Return True if a user message is a slash-command about the AI/harness itself.

    These turns are not part of the work conversation and should be excluded from
    session exports (e.g. /usage, /context, /cost, /memory, /help, etc.). Handles
    both plain "/model" text and the <command-name>/model</command-name> block the
    harness expands typed commands into.
    """
    text = text.strip()
    if m := _COMMAND_NAME_TAG_RE.search(text):
        text = m.group(1)
    return bool(_AI_META_COMMAND_RE.match(text))


def is_local_command_output(text: str) -> bool:
    """Return True if a user turn is a <local-command-stdout/stderr> block."""
    return bool(_LOCAL_COMMAND_OUTPUT_RE.match(text.strip()))

def detect_harness() -> str:
    """Detect which AI harness is currently running."""
    # Check for Claude Code
    if os.getenv("CLAUDE_SESSION_ID"):
        return "claude-code"

    # Check for Antigravity IDE
    if os.getenv("ANTIGRAVITY_AGENT") or os.getenv("ANTIGRAVITY_CONVERSATION_ID"):
        return "antigravity"

    try:
        subprocess.run(["claude", "--version"], capture_output=True, check=True, timeout=2)
        return "claude-code"
    except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired):
        pass

    # Check for Hermes
    if os.getenv("HERMES_API_KEY") or os.getenv("HERMES_MODEL"):
        return "hermes"

    # Check for other local harnesses
    if os.getenv("LOCALAI_API_URL") or os.getenv("OLLAMA_HOST"):
        return "local-inference"

    return "unknown"


def get_model(cli_model: Optional[str] = None) -> str:
    """Determine which model to use for summarization."""
    # 1. Explicit CLI argument
    if cli_model:
        return cli_model

    # 2. Explicit environment variable override
    if env_model := os.getenv("CLAUDE_EXPORT_MODEL"):
        return env_model

    # 3. The session's own provider: a Claude Code session is summarized by Haiku, never
    # sent to Gemini just because agy is installed (2026-12-25). Read from the environment:
    # detect_harness() calls any machine with `claude` on it claude-code.
    if os.getenv("CLAUDECODE") or os.getenv("CLAUDE_CODE_SESSION_ID") or os.getenv("CLAUDE_SESSION_ID"):
        return "claude-p-haiku"

    # Antigravity, or a plain terminal: Gemini Flash via the agy CLI if available
    try:
        subprocess.run(["agy", "--version"], capture_output=True, check=True, timeout=2)
        return DEFAULT_GEMINI
    except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired):
        pass

    harness = detect_harness()

    # 4. If in Claude Code or claude is available, use subscription (Haiku)
    if harness == "claude-code":
        return "claude-p-haiku"

    try:
        subprocess.run(["claude", "--version"], capture_output=True, check=True, timeout=2)
        return "claude-p-haiku"
    except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired):
        pass

    # 3. If not in Claude Code, check what's available and prompt user
    print(f"\nDetected harness: {harness}", file=sys.stderr)
    print("To use a different model, set CLAUDE_EXPORT_MODEL environment variable:", file=sys.stderr)
    print("  export CLAUDE_EXPORT_MODEL='mlx://hermes-2-pro-mistral'", file=sys.stderr)
    print("  export CLAUDE_EXPORT_MODEL='ollama://mistral'", file=sys.stderr)
    print("  export CLAUDE_EXPORT_MODEL='openrouter://meta-llama/llama-2-7b-chat:free'", file=sys.stderr)
    print("", file=sys.stderr)

    # Check for MLX
    try:
        subprocess.run(["python3", "-c", "import mlx_lm"], capture_output=True, check=True, timeout=2)
        print("Using MLX (local, free)...", file=sys.stderr)
        return "mlx://hermes-2-pro-mistral"
    except (subprocess.TimeoutExpired, FileNotFoundError, subprocess.CalledProcessError):
        pass

    # Check for Ollama
    try:
        subprocess.run(["ollama", "--version"], capture_output=True, check=True, timeout=2)
        print("Using Ollama (local, free)...", file=sys.stderr)
        return "ollama://mistral"
    except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired):
        pass

    # Check for OpenRouter
    if os.getenv("OPENROUTER_API_KEY"):
        print("Using OpenRouter free tier (cheap)...", file=sys.stderr)
        return "openrouter://meta-llama/llama-2-7b-chat:free"

    # Fallback: Claude Code if available
    return "claude-p-haiku"


def parse_agy_transcript(path: Path, session_id: str) -> list[str]:
    """Reconstruct conversation from Antigravity IDE JSONL transcript."""
    target_path = path
    if path.name == "transcript.jsonl":
        full_path = path.parent / "transcript_full.jsonl"
        if full_path.is_file():
            target_path = full_path

    turns = []
    skip_next_assistant = False
    with open(target_path, "r", errors="ignore") as f:
        for line in f:
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue

            etype = entry.get("type")
            if etype == "USER_INPUT":
                content = entry.get("content")
                if not isinstance(content, str) or not content.strip():
                    continue
                m = re.search(r"<USER_REQUEST>(.*?)</USER_REQUEST>", content, re.DOTALL)
                text = m.group(1).strip() if m else content.strip()
                if is_ai_meta_command(text):
                    skip_next_assistant = True
                    continue
                skip_next_assistant = False
                user_turn = f"**User:**\n\n{text}\n"
                if turns and turns[-1] == user_turn:
                    continue
                turns.append(user_turn)
            elif etype == "PLANNER_RESPONSE":
                if skip_next_assistant:
                    continue
                content = entry.get("content")
                if isinstance(content, str) and content.strip():
                    turns.append(f"**Assistant:**\n\n{content.strip()}\n")

    if not turns:
        raise ValueError(f"No conversation content found for session {session_id}")
    return turns


def parse_claude_transcript(path: Path, session_id: str) -> list[str]:
    """Reconstruct conversation from Claude Code JSONL transcript."""
    turns = []
    skip_next_assistant = False
    skip_next_output = False
    with open(path, "r", errors="ignore") as f:
        for line in f:
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue

            if entry.get("isSidechain"):
                continue

            content = entry.get("message", {}).get("content")

            if entry.get("type") == "user" and isinstance(content, str):
                if skip_next_output and is_local_command_output(content):
                    skip_next_output = False
                    continue
                skip_next_output = False
                if is_ai_meta_command(content):
                    skip_next_assistant = True
                    skip_next_output = True
                    continue
                skip_next_assistant = False
                turns.append(f"**User:**\n\n{content}\n")
            elif entry.get("type") == "assistant" and isinstance(content, list):
                if skip_next_assistant:
                    skip_next_assistant = False
                    continue
                text = "\n".join(b["text"] for b in content if b.get("type") == "text")
                if text.strip():
                    turns.append(f"**Assistant:**\n\n{text}\n")

    if not turns:
        raise ValueError(f"No conversation content found for session {session_id}")
    return turns


def get_session_turns(session_id: str, transcript_path: str = "") -> list[str]:
    """
    Reconstruct the conversation from on-disk JSONL transcript,
    one rendered markdown block per turn. Supports both Antigravity IDE
    and Claude Code transcripts.
    """
    path = None
    if transcript_path:
        p = Path(transcript_path)
        if p.is_file():
            path = p
        else:
            raise FileNotFoundError(f"Specified transcript file not found: {transcript_path}")
    else:
        # 1. Check Antigravity brain directories
        brain_dirs = [
            Path.home() / ".gemini" / "antigravity" / "brain",
            Path.home() / ".gemini" / "antigravity-ide" / "brain",
            Path.home() / ".gemini" / "antigravity-cli" / "brain",
        ]
        if os.getenv("ANTIGRAVITY_APP_DATA_DIR"):
            brain_dirs.insert(0, Path(os.environ["ANTIGRAVITY_APP_DATA_DIR"]) / "brain")
        agy_candidate = None
        for bdir in brain_dirs:
            cand = bdir / session_id / ".system_generated" / "logs" / "transcript.jsonl"
            if cand.is_file():
                agy_candidate = cand
                break
        if agy_candidate:
            path = agy_candidate
        else:
            # 2. Check Claude Code projects
            matches = list((Path.home() / ".claude" / "projects").glob(f"*/{session_id}.jsonl"))
            if matches:
                path = matches[0]
            else:
                raise FileNotFoundError(f"No transcript found for session {session_id}")

    # Detect format
    is_agy = "antigravity" in str(path) or "brain" in str(path)
    if not is_agy:
        try:
            with open(path, "r", errors="ignore") as f:
                for line in f:
                    if line.strip():
                        entry = json.loads(line)
                        if entry.get("type") in ("USER_INPUT", "PLANNER_RESPONSE", "CONVERSATION_HISTORY") or "source" in entry:
                            is_agy = True
                        break
        except Exception:
            pass

    if is_agy:
        return parse_agy_transcript(path, session_id)
    else:
        return parse_claude_transcript(path, session_id)


# --- Appending to a previous export of the same session -------------------

# Sentinel that opens each appended section. Exact-match so continuation
# headings can be stripped before diffing without touching turn content.
_CONT_SENTINEL = "<!-- export-continued -->"
_CONT_RE = re.compile(rf"\n*{re.escape(_CONT_SENTINEL)}\n### Continued [^\n]*\n", re.M)
_TURN_RE = re.compile(r"^\*\*(?:User|Assistant):\*\*$", re.M)


def find_existing_export(output_dir: Path, session_id: str) -> Optional[Path]:
    """Newest export in output_dir whose frontmatter records this session, if any."""
    pattern = re.compile(rf"^session_id: {re.escape(session_id)}\s*$", re.M)
    matches = [p for p in output_dir.glob("*.md") if pattern.search(p.read_text()[:2000])]
    return max(matches, key=lambda p: p.stat().st_mtime, default=None)


def split_turns(exported: str) -> list[str]:
    """Split a previously exported markdown file back into turn blocks."""
    body = _CONT_RE.sub("\n", exported)
    starts = [m.start() for m in _TURN_RE.finditer(body)]
    return [body[a:b].strip() for a, b in zip(starts, starts[1:] + [len(body)])]


def turns_after(old: list[str], new: list[str]) -> list[str]:
    """Turns in `new` that follow everything already present in `old`.

    Diffs the two turn lists and returns the tail of `new` past the last
    common block, so re-exports append only what the session has said since.
    """
    old = [t.strip() for t in old]
    stripped = [t.strip() for t in new]
    blocks = difflib.SequenceMatcher(None, old, stripped, autojunk=False).get_matching_blocks()
    last = max((b for b in blocks if b.size), key=lambda b: b.b + b.size, default=None)
    return new if last is None else new[last.b + last.size:]


def _set_field(frontmatter: str, key: str, value: str) -> str:
    """Replace `key:` in a frontmatter block, or append it if absent."""
    line = f"{key}: {value}"
    updated, count = re.subn(rf"(?m)^{re.escape(key)}: ?.*$", lambda _: line, frontmatter)
    return updated if count else frontmatter.rstrip("\n") + "\n" + line + "\n"


def update_frontmatter(exported: str, **fields: str) -> str:
    """Rewrite frontmatter fields in place, preserving field order."""
    if not exported.startswith("---\n"):
        raise ValueError("export has no frontmatter to update")
    end = exported.index("\n---\n", 3) + 1
    frontmatter = exported[4:end]
    for key, value in fields.items():
        frontmatter = _set_field(frontmatter, key, value)
    return "---\n" + frontmatter + exported[end:]


def sample_transcript(text: str, budget: int = 6000) -> str:
    """Head+middle+tail sample so summaries reflect the whole arc, not just the opening."""
    if len(text) <= budget:
        return text
    chunk = budget // 3
    mid_start = len(text) // 2 - chunk // 2
    return (
        text[:chunk]
        + "\n[... elided ...]\n"
        + text[mid_start:mid_start + chunk]
        + "\n[... elided ...]\n"
        + text[-chunk:]
    )


def agy_same_tier(model: str) -> str:
    """The model `agy models` lists at the retired model's tier (`-low`, `-high`), or "" if none.

    agy retires names (gemini-3.7 on 2026-10-12, gemini-3.8 on 2026-11-30); re-resolving per run keeps
    exports on agy instead of sending every one to Haiku until someone edits DEFAULT_GEMINI.
    """
    name = model.split("://")[-1]
    tier = name.rsplit("-", 1)[-1]
    try:
        out = subprocess.run(["agy", "models"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return ""
    if out.returncode != 0:
        return ""
    ids = [line.split("\t", 1)[0].strip() for line in out.stdout.splitlines()]
    return next((i for i in ids if i.startswith("gemini-") and i.endswith("-" + tier) and i != name), "")


def generate_summary_and_tags(conversation: str, model: str) -> tuple[str, list[str]]:
    """
    Use Claude to generate a concise summary and semantic tags.
    """
    if len(conversation.strip()) < 200:
        print(
            f"Error: transcript is only {len(conversation.strip())} chars after stripping - "
            "likely loaded the wrong session or an empty one. Refusing to summarize emptiness.",
            file=sys.stderr,
        )
        sys.exit(1)

    prompt = f"""Analyze this conversation and provide:
1. A one-line summary (max 60 characters)
2. Exactly 3-5 semantic tags (comma-separated, lowercase, no brackets)

Focus on what the conversation is ABOUT, not actions to take.
Use semantic tags like: [trading, architecture, debugging, learning, strategy, analysis, etc.]

Examples:
- Summary: "Fundamental analysis backtesting strategy"
  Tags: trading, backtesting, strategy, learning

- Summary: "Design patterns for agentic systems"
  Tags: architecture, agents, design-patterns, learning

CONVERSATION:
{sample_transcript(conversation)}

Respond with ONLY these two lines (no other text):
SUMMARY: [your 60-char summary]
TAGS: [tag1, tag2, tag3, ...]"""

    # ponytail: two attempts, no fallback. A silent "Exported conversation" placeholder
    # writes a mis-named file the operator has to fix by hand; failing here costs a re-run
    # of a command whose transcript is still on disk.
    for attempt in (1, 2):
        try:
            if model in ("claude-p", "claude-p-haiku", "claude-p-sonnet"):
                # claude -p spends the subscription's session limit; the suffix picks the model
                pick = ["--model", model.rsplit("-", 1)[1]] if model != "claude-p" else []
                result = subprocess.run(
                    # bare: no MCP servers, plugins or CLAUDE.md for a two-line answer (~105K tokens, 2026-12-03)
                    ["claude", "-p", *pick, "--strict-mcp-config", "--setting-sources", "",
                     "--disable-slash-commands", "--tools", "", "--", prompt],
                    input="",
                    capture_output=True,
                    text=True,
                    timeout=60
                )
            elif model.startswith("gemini") or model.startswith("agy://") or model.startswith("gemini://"):
                model_name = model
                if "://" in model:
                    model_name = model.split("://")[1]
                if model_name in ("gemini", "gemini-4"):
                    model_name = DEFAULT_GEMINI
                result = subprocess.run(
                    ["agy", "--model", model_name, "-p", prompt],
                    capture_output=True,
                    text=True,
                    timeout=60
                )
            elif model.startswith("mlx://"):
                model_name = model.split("://")[1]
                result = subprocess.run(
                    ["python3", "-m", "mlx_lm.generate", "--model", model_name, "--prompt", prompt, "--max-tokens", "200"],
                    capture_output=True,
                    text=True,
                    timeout=45
                )
            elif model.startswith("ollama://"):
                model_name = model.split("://")[1]
                result = subprocess.run(
                    ["ollama", "run", model_name, prompt],
                    capture_output=True,
                    text=True,
                    timeout=30
                )
            elif model.startswith("omlx://"):
                # The local omlx server (OpenAI-compatible); OMLX_URL overrides the default port.
                # Its models reason before answering, so the budget is larger than 200.
                result = _call_openrouter(prompt, model.split("://")[1],
                                          url=os.getenv("OMLX_URL", "http://localhost:8000/v1") + "/chat/completions",
                                          api_key=os.getenv("OMLX_API_KEY", ""), max_tokens=1500, timeout=300)
            elif model.startswith("openrouter://"):
                model_name = model.split("://")[1]
                # OpenRouter API call
                result = _call_openrouter(prompt, model_name)
            else:
                raise ValueError(f"Unknown model: {model}")

            if result.returncode != 0:
                # The end, not the start: agy prints config warnings first and the error last, so the
                # quota line was cut off and the Haiku retry below never ran (2026-12-19).
                raise RuntimeError(f"exit {result.returncode}: {result.stderr.strip()[-600:]}")

            output = result.stdout.strip()

            # Parse response
            summary = ""
            tags = []
            for line in output.split("\n"):
                line_clean = line.strip()
                line_clean = re.sub(r"^[\*\-\s]*", "", line_clean)
                if line_clean.upper().startswith("SUMMARY:"):
                    summary = re.sub(r"^SUMMARY:\s*", "", line_clean, flags=re.IGNORECASE).strip().strip('"*')
                elif line_clean.upper().startswith("TAGS:"):
                    tags_str = re.sub(r"^TAGS:\s*", "", line_clean, flags=re.IGNORECASE).strip().strip("[]")
                    tags = [t.strip().strip('"*\'') for t in tags_str.split(",") if t.strip()]

            if not summary or not tags:
                raise RuntimeError(f"no SUMMARY/TAGS lines in output: {output[:300]!r}")

            return summary, tags[:5]  # Enforce max 5 tags

        except Exception as e:
            print(f"Summary attempt {attempt}/2 failed via {model}: {e}", file=sys.stderr)
            # agy's quota is a real model being out, not a bad answer: the retry goes to Haiku on the
            # subscription instead of hitting the same wall (2026-11-30, quota out ~63h).
            # A retired model name is the same wall: the retry goes to Haiku, and the message
            # names the fix (gemini-3.7 on 2026-10-12, gemini-3.8 on 2026-11-30).
            retired = "not recognized as a known model" in str(e)
            if model.startswith(("gemini", "agy://")) and retired and (current := agy_same_tier(model)):
                print(f"  agy no longer knows {model}; retrying on {current} (update DEFAULT_GEMINI)", file=sys.stderr)
                model = current
            elif model.startswith(("gemini", "agy://")) and (retired or re.search(r"quota reached|RESOURCE_EXHAUSTED", str(e))):
                model = "claude-p-haiku"
                print("  retrying via claude-p-haiku", file=sys.stderr)

    print(
        f"Error: {model} produced no usable summary in 2 attempts. Nothing was written.\n"
        "Re-run the export, or pass --model to use a different summarizer.",
        file=sys.stderr,
    )
    sys.exit(1)


def _call_openrouter(prompt: str, model: str, url: str = "https://openrouter.ai/api/v1/chat/completions",
                     api_key: str | None = None, max_tokens: int = 200,
                     timeout: int | None = None) -> subprocess.CompletedProcess:
    """One OpenAI-compatible chat call: OpenRouter by default, or a local server (omlx)."""
    import urllib.request
    import json as json_module

    if api_key is None:
        api_key = os.getenv("OPENROUTER_API_KEY")
        if not api_key:
            raise ValueError("OPENROUTER_API_KEY not set")

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    data = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
    }

    req = urllib.request.Request(
        url,
        data=json_module.dumps(data).encode(),
        headers=headers,
        method="POST"
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            result = json_module.loads(response.read())
            text = result["choices"][0]["message"]["content"]
            return subprocess.CompletedProcess(
                args="openrouter",
                returncode=0,
                stdout=text,
                stderr=""
            )
    except Exception as e:
        return subprocess.CompletedProcess(
            args="openrouter",
            returncode=1,
            stdout="",
            stderr=str(e)
        )


def format_markdown(conversation: str, summary: str, tags: list[str],
                    session_id: str, user_note: str, project_path: str, model: str) -> str:
    """Format the conversation as markdown with frontmatter."""

    # Create filename from summary
    slug = re.sub(r"[^a-z0-9]+", "-", summary.lower()).strip("-")[:40]
    now = datetime.now()
    filename = f"{now.strftime('%Y-%m-%d-%H%M')}-{slug}.md"

    # Build frontmatter
    frontmatter = f"""---
date: {now.isoformat()}
session_id: {session_id}
summary: {summary}
tags: {json.dumps(tags)}
project: {project_path}
user_note: {user_note if user_note else ""}
model_used: {model}
---

# {summary}

**Exported:** {now.strftime('%B %d, %Y at %H:%M')}
**Session:** `{session_id}`
**Tags:** {', '.join(f'`{t}`' for t in tags)}

{f'**Note:** {user_note}' if user_note else ''}

## Conversation

{conversation}
"""

    return frontmatter, filename


REDACT_FILE = Path(os.environ.get(
    "EXPORT_SESSION_REDACT_FILE", Path.home() / ".agents" / "redact-terms.txt"))


def load_redactions(path: Path = None) -> list[str]:
    """Terms to strip from an export, one per line, '#' comments allowed.

    The terms live OUTSIDE this script on purpose. An export lands in a tracked
    directory, so anything the operator will not have in a repo must not be in
    the exporter either - this skill is itself synced across machines and tools.
    Missing file means no redaction, which is the right default for anyone who
    has not opted in.
    """
    p = path or REDACT_FILE
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    return [ln.strip() for ln in lines if ln.strip() and not ln.lstrip().startswith("#")]


def redact(text: str, terms: list[str]) -> tuple[str, int]:
    """Case-insensitively replace each term with [REDACTED]. Returns (text, hits).

    Whole-word-ish: bounded by non-word characters so 'tuck' does not maul
    'Kentucky'. Longest terms first so 'Acme Global' wins over 'Acme'.
    """
    hits = 0
    for term in sorted(terms, key=len, reverse=True):
        # `(?:\\?b)?` absorbs a regex-escape artifact on either side. A logged
        # `grep "\bTerm\b"` reaches a transcript as `\bTerm\b`, or as `bTerm`
        # once the backslashes are lost, and a bare `(?<!\w)` guard refuses the
        # second because `b` is a word character. Caught 2026-08-21 when the
        # export of a session that was fixing this leaked the term twice.
        # The outer boundaries still span the whole match, so `bTermless` is
        # left alone rather than mauled down to `Termless`.
        pattern = re.compile(
            r"(?<!\w)(?:\\?b)?" + re.escape(term) + r"(?:\\?b)?(?!\w)", re.IGNORECASE)
        text, n = pattern.subn("[REDACTED]", text)
        hits += n
    return text, hits


EXIT_NO_TRANSCRIPT = 3


CARD_BYTES = 10_000        # agentic-os probes.context_findings, the nightly context_hygiene probe
NEXT_ACTION_CHARS = 2_500
DATED = re.compile(r"^## .*\b\d{4}-\d{2}-\d{2}\b.*$", re.M)


def rollover_card(idx: Path) -> list[str]:
    """Progressive disclosure, done here instead of remembered: over budget, every
    dated `## ... YYYY-MM-DD` section but the newest moves verbatim to findings.md
    beside the card, newest first. trading-system's card reached 15,962 bytes on
    2026-12-11 because the move was a habit. Returns what is still wrong."""
    text = idx.read_text()
    if len(text.encode()) > CARD_BYTES:
        heads = list(DATED.finditer(text))
        if len(heads) > 1:
            def end(m):  # a section runs to the next `## ` heading or the end
                n = re.search(r"^## ", text[m.end():], re.M)
                return m.end() + n.start() if n else len(text)
            ranked = sorted(heads, key=lambda m: re.search(r"\d{4}-\d{2}-\d{2}", m[0])[0], reverse=True)
            move = sorted(ranked[1:], key=lambda m: m.start())
            chunks = [text[m.start():end(m)].rstrip() + "\n" for m in move]
            for m in reversed(move):
                text = text[:m.start()] + text[end(m):]
            f = idx.parent / "findings.md"
            old = f.read_text() if f.exists() else f"# {idx.parent.name}: findings and earlier state\n\nMoved from `_index.md` by /export-session to keep the card under {CARD_BYTES:,} bytes.\n"
            first = re.search(r"^## ", old, re.M)
            at = first.start() if first else len(old)
            f.write_text(old[:at].rstrip() + "\n\n" + "\n".join(chunks) + "\n" + old[at:])
            idx.write_text(text)
            print(f"card rollover: {len(chunks)} dated section(s) moved to {f}", file=sys.stderr)
    left = []
    size = len(text.encode())
    if size > CARD_BYTES:
        left.append(f"{idx} is {size:,} bytes, over {CARD_BYTES:,}: move finished detail to findings.md")
    fm = re.search(r"^---\n(.*?)\n---", text, re.S)
    na = extract_next_action_from_yaml(fm[1]) if fm else ""
    if na and len(na) > NEXT_ACTION_CHARS:
        left.append(f"next_action is {len(na):,} characters, over {NEXT_ACTION_CHARS:,}: move detail into the card body")
    return left


def validate_next_action(text: str) -> list[str]:
    """Validate next_action text according to resume point rules.

    Returns a list of error strings. Empty list indicates valid next_action.

    Enforces:
    1. next_action must not stall on operator actions or passive waiting states
       (e.g. starts with 'Waits on operator', 'Waiting on operator', 'WAITING', etc.).
    2. Manual human actions (sign-offs, external calls, reviews, rulings) belong
       exclusively in '## Operator next steps' and must not stall next_action.
    """
    errors = []
    if not text or not text.strip():
        return errors

    trimmed = text.strip()

    # Rule 1: Flag draft next_action that starts with "Waits on operator" or passive waiting states
    stall_start_patterns = [
        (
            re.compile(r"^\s*waits?\s+on\s+operator\b", re.IGNORECASE),
            "Draft next_action starts with 'Waits on operator'. Manual human actions (sign-offs, external calls, reviews) "
            "belong exclusively in '## Operator next steps' and must never stall frontmatter next_action. "
            "Inspect backlog.md (or BACKLOG.md) and draft the next unblocked engineering item into next_action.",
        ),
        (
            re.compile(r"^\s*waiting\s*(?:on|for)?\s*operator\b", re.IGNORECASE),
            "Draft next_action starts with waiting on operator. Manual human actions belong exclusively in "
            "'## Operator next steps' and must never stall frontmatter next_action. "
            "Inspect backlog.md (or BACKLOG.md) and draft the next unblocked engineering item into next_action.",
        ),
        (
            re.compile(r"^\s*waiting\b", re.IGNORECASE),
            "Draft next_action starts with passive waiting state ('WAITING'). next_action must strictly carry an "
            "autonomous, checkable engineering goal for an agent session. If waiting on human action, record it in "
            "'## Operator next steps' and promote an unblocked backlog item.",
        ),
    ]

    for pat, msg in stall_start_patterns:
        if pat.search(trimmed):
            errors.append(msg)
            break

    # Rule 2: Flag phrases where manual human actions stall next_action
    human_wait_patterns = [
        re.compile(r"\bwaits?\s+on\s+(?:operator|human|user|review|sign-?off|approval|ruling)\b", re.IGNORECASE),
        re.compile(r"\bwaiting\s+(?:on|for)\s+(?:operator|human|user|review|sign-?off|approval|ruling)\b", re.IGNORECASE),
        re.compile(r"\boperator\s+(?:sign-?off|review|approval|call)\b", re.IGNORECASE),
    ]
    for pat in human_wait_patterns:
        m = pat.search(trimmed)
        if m and not errors:
            errors.append(
                f"next_action contains human/operator dependency ({m.group(0)!r}). "
                "Manual human actions belong exclusively in '## Operator next steps'; "
                "next_action must strictly carry an autonomous, checkable engineering goal."
            )
            break

    return errors


def find_project_backlog(project_dir: Path) -> Optional[Path]:
    """Find backlog.md or BACKLOG.md in project_dir or immediate children."""
    candidates = ["backlog.md", "BACKLOG.md"]
    for c in candidates:
        p = project_dir / c
        if p.is_file():
            return p
    for c in candidates:
        for p in project_dir.glob(f"*/{c}"):
            if p.is_file():
                return p
    return None


def survey_backlog(backlog_path: Path) -> list[dict]:
    """Inspect backlog.md (or BACKLOG.md) and extract open items and triggers.

    Returns a list of dicts: [{'title': ..., 'trigger': ..., 'body': ...}]
    """
    if not backlog_path.is_file():
        return []

    content = backlog_path.read_text(errors="ignore")
    # Split by level 2 headings
    sections = re.split(r"(?m)^##\s+", content)
    items = []
    for sec in sections[1:]:
        lines = sec.splitlines()
        if not lines:
            continue
        title = lines[0].strip()
        body = "\n".join(lines[1:]).strip()

        # Skip if explicitly marked closed/done in heading
        if re.search(r"\b(CLOSED|DONE|SHIPPED|MOVED)\b", title, re.IGNORECASE):
            continue

        # Check for trigger
        trigger_match = re.search(r"\*\*Trigger:?\*\*\s*(.+)", body, re.IGNORECASE)
        if not trigger_match:
            trigger_match = re.search(r"Trigger:?\s*(.+)", body, re.IGNORECASE)
        trigger = trigger_match.group(1).strip() if trigger_match else ""

        items.append({
            "title": title,
            "trigger": trigger,
            "body": body,
        })
    return items


def extract_next_action_from_yaml(frontmatter_text: str) -> Optional[str]:
    """Extract next_action value from frontmatter string."""
    m = re.search(r"(?m)^next_action:\s*(.*)$", frontmatter_text)
    if not m:
        return None
    val = m.group(1).strip()
    if val in (">", ">-", "|", "|-"):
        # multiline scalar - grab subsequent indented lines
        start_idx = m.end()
        subsequent = frontmatter_text[start_idx:]
        lines = []
        for line in subsequent.splitlines():
            if line.startswith("  ") or line.startswith("\t") or not line.strip():
                lines.append(line.strip())
            else:
                break
        return " ".join(l for l in lines if l)
    return val.strip('"\'')


def main():
    parser = argparse.ArgumentParser(description="Export Claude/Antigravity sessions to markdown")
    parser.add_argument("--session-id", default="", help="Session ID to export")
    parser.add_argument("--transcript", default="", help="Optional explicit path to transcript file")
    parser.add_argument("--model", default="", help="Summarizer model (e.g. gemini-4, claude-p-haiku)")
    parser.add_argument("--output-dir", default="", help="Output directory")
    parser.add_argument("--user-note", default="", help="Optional user note")
    parser.add_argument("--project-root", default="",
                        help="Project root recorded in frontmatter (defaults to output dir's parent)")
    parser.add_argument("--new", action="store_true",
                        help="Always write a new file, even if this session was exported before")
    parser.add_argument("--validate-next-action", default="",
                        help="Validate draft next_action string and exit (0=valid, 1=invalid)")
    parser.add_argument("--survey-backlog", default="", nargs="?", const=".",
                        help="Inspect backlog.md in specified directory (or cwd) and list open items")

    args = parser.parse_args()

    if args.validate_next_action:
        errors = validate_next_action(args.validate_next_action)
        if errors:
            for err in errors:
                print(f"Error: {err}", file=sys.stderr)
            sys.exit(1)
        print("✓ next_action is valid")
        sys.exit(0)

    if args.survey_backlog:
        p = Path(args.survey_backlog)
        backlog_file = p if p.is_file() else find_project_backlog(p)
        if not backlog_file:
            print(f"No backlog.md found in {p}", file=sys.stderr)
            sys.exit(1)
        items = survey_backlog(backlog_file)
        print(f"Found {len(items)} open backlog item(s) in {backlog_file}:")
        for idx, item in enumerate(items, 1):
            trig_info = f" (Trigger: {item['trigger'][:60]}...)" if item['trigger'] else " (No trigger)"
            print(f"  {idx}. {item['title']}{trig_info}")
        sys.exit(0)

    if not args.session_id or not args.output_dir:
        parser.error("--session-id and --output-dir are required for session export")

    try:
        output_dir = Path(args.output_dir)
        project_root = args.project_root or str(output_dir.parent.parent)

        # Check project root _index.md next_action if present
        idx_file = Path(project_root) / "_index.md"
        if idx_file.is_file():
            try:
                fm_match = re.search(r"^---\n(.*?)\n---", idx_file.read_text(errors="ignore"), re.DOTALL)
                na_val = extract_next_action_from_yaml(fm_match.group(1)) if fm_match else ""
                errors = (validate_next_action(na_val) if na_val else []) + rollover_card(idx_file)
                if errors:
                    print(f"\n⚠️  Resume point validation warning in {idx_file}:", file=sys.stderr)
                    for err in errors:
                        print(f"   - {err}", file=sys.stderr)
            except Exception:
                pass

        # Get model
        model = get_model(cli_model=args.model)

        # Retrieve session context
        print(f"Retrieving session {args.session_id}...", file=sys.stderr)
        try:
            turns = get_session_turns(args.session_id, transcript_path=args.transcript)
        except FileNotFoundError as e:
            # Exit 3 = this harness left no transcript we can parse. The skill
            # skips the transcript step; the resume point already stands.
            print(f"Transcript skipped: {e}", file=sys.stderr)
            sys.exit(EXIT_NO_TRANSCRIPT)
        conversation = "\n".join(turns)

        existing = None if args.new else find_existing_export(output_dir, args.session_id)

        if existing:
            exported = existing.read_text()
            fresh = turns_after(split_turns(exported), turns)
            if not fresh:
                print(f"\n✓ {existing} is already up to date ({len(turns)} turns); nothing to append.")
                return

            print(f"Generating summary and tags (using {model})...", file=sys.stderr)
            summary, tags = generate_summary_and_tags(conversation, model)

            # Scrub before writing, never after: an export lands in a tracked
            # directory, and a file that has to be fixed up post-write has already
            # been committable for however long that took.
            fresh_text = "\n".join(fresh)
            terms = load_redactions()
            if terms:
                fresh_text, hits = redact(fresh_text, terms)
                print(f"Redaction: {len(terms)} term(s) from {REDACT_FILE}, "
                      f"{hits} occurrence(s) replaced", file=sys.stderr)
            else:
                print(f"Redaction: no term list at {REDACT_FILE} - nothing scrubbed",
                      file=sys.stderr)

            now = datetime.now()
            fields = {"summary": summary, "tags": json.dumps(tags), "updated": now.isoformat()}
            if args.user_note:
                fields["user_note"] = args.user_note
            exported = update_frontmatter(exported, **fields)
            exported = (
                exported.rstrip("\n")
                + f"\n\n{_CONT_SENTINEL}\n### Continued {now.strftime('%B %d, %Y at %H:%M')}\n\n"
                + fresh_text
                + "\n"
            )
            existing.write_text(exported)

            print(f"\n✓ Appended {len(fresh)} new turns to: {existing}")
            print(f"Summary: {summary}")
            print(f"Tags: {', '.join(tags)}")
            if args.user_note:
                print(f"Note: {args.user_note}")
            if terms:
                print(f"Redacted: {hits} occurrence(s) of {len(terms)} protected term(s)")
            return

        # Generate summary and tags
        print(f"Generating summary and tags (using {model})...", file=sys.stderr)
        summary, tags = generate_summary_and_tags(conversation, model)

        # Format as markdown
        project_root = args.project_root or str(output_dir.parent.parent)
        markdown, filename = format_markdown(
            conversation, summary, tags, args.session_id,
            args.user_note, project_root, model
        )

        # Scrub before writing, never after: an export lands in a tracked
        # directory, and a file that has to be fixed up post-write has already
        # been committable for however long that took.
        terms = load_redactions()
        if terms:
            markdown, hits = redact(markdown, terms)
            print(f"Redaction: {len(terms)} term(s) from {REDACT_FILE}, "
                  f"{hits} occurrence(s) replaced", file=sys.stderr)
        else:
            print(f"Redaction: no term list at {REDACT_FILE} - nothing scrubbed",
                  file=sys.stderr)

        # Write to file
        output_path = output_dir / filename
        output_path.write_text(markdown)

        # Print summary
        print(f"\n✓ Exported to: {output_path}")
        print(f"Summary: {summary}")
        print(f"Tags: {', '.join(tags)}")
        if args.user_note:
            print(f"Note: {args.user_note}")
        if terms:
            print(f"Redacted: {hits} occurrence(s) of {len(terms)} protected term(s)")

    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


def selftest():
    """Check meta-command filtering, then the append path: splitting, diffing, frontmatter rewrite."""
    # /model expands to a <command-name> block, not plain "/model" text - must
    # still be detected, along with its separate <local-command-stdout> turn.
    assert is_ai_meta_command(
        "<command-name>/model</command-name>\n            "
        "<command-message>model</command-message>\n            <command-args></command-args>"
    )
    assert is_ai_meta_command(
        "<command-message>export-session</command-message>\n<command-name>/model</command-name>"
    )
    assert not is_ai_meta_command(
        "<command-message>export-session</command-message>\n<command-name>/export-session</command-name>"
    )
    assert is_local_command_output(
        "<local-command-stdout>Set model to \x1b[1mOpus 5\x1b[22m and saved as your default</local-command-stdout>"
    )
    assert not is_ai_meta_command("plain conversation text, no command here")

    redacted, hits = redact("Acme Global signed with Acme, not Kentucky Acme Corp.", ["Acme Global", "Acme"])
    assert redacted == "[REDACTED] signed with [REDACTED], not Kentucky [REDACTED] Corp.", redacted
    assert hits == 3

    turns = [
        "**User:**\n\nfirst question\n",
        "**Assistant:**\n\n### A heading inside a reply\n\nfirst answer\n",
        "**User:**\n\nok\n",
        "**Assistant:**\n\nsecond answer\n",
        "**User:**\n\nok\n",  # duplicate text, must not collapse
    ]
    exported = (
        "---\ndate: 2026-08-10T22:00:00\nsession_id: abc\nsummary: Old\n"
        'tags: ["a"]\nuser_note: \nmodel_used: claude-p-haiku\n---\n\n'
        "# Old\n\n## Conversation\n\n" + "\n".join(turns[:2]) + "\n"
    )

    assert split_turns(exported) == [t.strip() for t in turns[:2]], split_turns(exported)
    assert turns_after(split_turns(exported), turns) == turns[2:]

    updated = update_frontmatter(exported, summary="New", tags='["b"]', updated="2026-08-10T23:00:00")
    assert "summary: New" in updated and "summary: Old" not in updated
    assert 'tags: ["b"]' in updated
    assert "updated: 2026-08-10T23:00:00" in updated
    assert updated.index("summary:") < updated.index("tags:"), "field order not preserved"
    assert updated.split("---\n")[2].startswith("\n# Old"), "body mangled"

    # A second append: continuation sentinel is stripped, no turns re-appended.
    appended = (
        updated.rstrip("\n")
        + f"\n\n{_CONT_SENTINEL}\n### Continued August 10, 2026 at 23:00\n\n"
        + "\n".join(turns[2:])
        + "\n"
    )
    assert split_turns(appended) == [t.strip() for t in turns], split_turns(appended)
    assert turns_after(split_turns(appended), turns) == []
    assert turns_after(split_turns(appended), turns + ["**User:**\n\nmore\n"]) == ["**User:**\n\nmore\n"]

    # A summarizer that cannot produce a summary must abort, never return a placeholder.
    try:
        generate_summary_and_tags("x" * 500, "no-such-model://boom")
        raise AssertionError("summarizer returned a fallback instead of exiting")
    except SystemExit as e:
        assert e.code == 1, e.code

    # agy out of quota: the second attempt moves to Haiku rather than failing twice on agy.
    real_run, calls = subprocess.run, []
    def fake_run(cmd, **kw):
        calls.append(cmd[0])
        if cmd[0] == "agy":
            return subprocess.CompletedProcess(cmd, 3, "", "warning: ignored rule\n" * 50 + "error: Individual quota reached. Resets in 62h.")
        return subprocess.CompletedProcess(cmd, 0, "SUMMARY: Fallback works\nTAGS: [a, b]", "")
    subprocess.run = fake_run
    try:
        assert generate_summary_and_tags("x" * 500, DEFAULT_GEMINI) == ("Fallback works", ["a", "b"])
        assert calls == ["agy", "claude"], calls
    finally:
        subprocess.run = real_run

    # agy retired the model name: the retry re-resolves the same tier from `agy models` and stays on agy.
    calls.clear()
    def fake_retired(cmd, **kw):
        calls.append(cmd[:2] if cmd[1] == "models" else cmd[:3])
        if cmd[1] == "models":
            return subprocess.CompletedProcess(cmd, 0, "gemini-9-x-high\tX\ngemini-9-x-low\tX\n", "")
        if cmd[0] == "agy" and cmd[2] == DEFAULT_GEMINI:
            return subprocess.CompletedProcess(cmd, 1, "", 'error: model gemini-x is not recognized as a known model or custom model in settings')
        return subprocess.CompletedProcess(cmd, 0, "SUMMARY: Fallback works\nTAGS: [a, b]", "")
    subprocess.run = fake_retired
    try:
        assert generate_summary_and_tags("x" * 500, DEFAULT_GEMINI) == ("Fallback works", ["a", "b"])
        assert calls == [["agy", "--model", DEFAULT_GEMINI], ["agy", "models"], ["agy", "--model", "gemini-9-x-low"]], calls
    finally:
        subprocess.run = real_run

    # Test Antigravity IDE transcript parsing (including retry deduplication)
    import tempfile
    with tempfile.NamedTemporaryFile("w+", suffix=".jsonl") as tf:
        tf.write(
            json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "<USER_REQUEST>\nHow to test AGY?\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nsome metadata\n</ADDITIONAL_METADATA>"}) + "\n"
            + json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "content": None}) + "\n"
            + json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "<USER_REQUEST>\nHow to test AGY?\n</USER_REQUEST>\n<USER_SETTINGS_CHANGE>\nmodel changed\n</USER_SETTINGS_CHANGE>"}) + "\n"
            + json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "content": "You test it like this."}) + "\n"
            + json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "/model haiku"}) + "\n"
            + json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "content": "Switched model."}) + "\n"
            + json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "Next real question"}) + "\n"
            + json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "content": "Next real answer"}) + "\n"
        )
        tf.flush()
        agy_turns = parse_agy_transcript(Path(tf.name), "test-session")
        assert len(agy_turns) == 4, f"Expected 4 turns, got {len(agy_turns)}"
        assert agy_turns[0] == "**User:**\n\nHow to test AGY?\n", agy_turns[0]
        assert agy_turns[1] == "**Assistant:**\n\nYou test it like this.\n", agy_turns[1]
        assert agy_turns[2] == "**User:**\n\nNext real question\n", agy_turns[2]
        assert agy_turns[3] == "**Assistant:**\n\nNext real answer\n", agy_turns[3]

    # A harness with no parseable transcript exits 3 so the skill skips, not fails.
    import tempfile
    r = subprocess.run([sys.executable, __file__, "--session-id", "no-such-session",
                        "--output-dir", tempfile.mkdtemp()], capture_output=True)
    assert r.returncode == EXIT_NO_TRANSCRIPT, r.stderr

    # Resume point next_action validation tests
    # Must flag draft next_action starting with "Waits on operator" or passive waiting states
    err1 = validate_next_action("Waits on operator review of Phase 2 spec.")
    assert err1 and "starts with 'Waits on operator'" in err1[0], err1
    err2 = validate_next_action("waits on operator steps 7 and 8 in _index.md")
    assert err2 and "starts with 'Waits on operator'" in err2[0], err2
    err3 = validate_next_action("Waiting on operator for credentials")
    assert err3 and "waiting on operator" in err3[0].lower(), err3
    err4 = validate_next_action("WAITING. Reference path tested and merged 2026-11-05.")
    assert err4 and "WAITING" in err4[0], err4
    err5 = validate_next_action("Phase 1 done, waits on operator sign-off")
    assert err5 and "operator dependency" in err5[0], err5

    # Checkable autonomous next_action must pass without errors
    assert not validate_next_action(
        "Objective: Build SQLite cache for session exporter.\n"
        "Plan: docs/PLAN.md\n"
        "Standing instruction: Work top to bottom.\n"
        "Done-when: tests pass."
    )
    assert not validate_next_action("")

    # YAML extraction test
    fm_single = "title: Test\nnext_action: \"Simple action\"\nstatus: active"
    assert extract_next_action_from_yaml(fm_single) == "Simple action"

    fm_folded = "title: Test\nnext_action: >-\n  Objective: Test\n  Plan: plan.md\nstatus: active"
    assert extract_next_action_from_yaml(fm_folded) == "Objective: Test Plan: plan.md"

    # CLI --validate-next-action test
    r_val_fail = subprocess.run(
        [sys.executable, __file__, "--validate-next-action", "Waits on operator to approve"],
        capture_output=True, text=True
    )
    assert r_val_fail.returncode == 1, r_val_fail.returncode
    assert "Waits on operator" in r_val_fail.stderr, r_val_fail.stderr

    r_val_ok = subprocess.run(
        [sys.executable, __file__, "--validate-next-action", "Objective: Complete Phase 2"],
        capture_output=True, text=True
    )
    assert r_val_ok.returncode == 0, r_val_ok.returncode
    assert "✓ next_action is valid" in r_val_ok.stdout, r_val_ok.stdout

    # Test backlog survey helper and CLI
    with tempfile.TemporaryDirectory() as td:
        tp = Path(td)
        backlog_content = (
            "# Backlog\n\n"
            "## 1. Automated backlog progression\n"
            "**What it is:** Draft next backlog item on objective complete.\n"
            "**Trigger:** An active objective completes.\n\n"
            "## 2. Deprecated task (CLOSED)\n"
            "**What it is:** Closed item.\n\n"
            "## 3. Secondary task\n"
            "**What it is:** Some secondary item.\n"
            "Trigger: When user requests it.\n"
        )
        (tp / "backlog.md").write_text(backlog_content)
        assert find_project_backlog(tp) == tp / "backlog.md"
        items = survey_backlog(tp / "backlog.md")
        assert len(items) == 2, f"Expected 2 open items, got {len(items)}"
        assert items[0]["title"] == "1. Automated backlog progression"
        assert items[0]["trigger"] == "An active objective completes."
        assert items[1]["title"] == "3. Secondary task"
        assert items[1]["trigger"] == "When user requests it."

        # CLI --survey-backlog test
        r_survey = subprocess.run(
            [sys.executable, __file__, "--survey-backlog", td],
            capture_output=True, text=True
        )
        assert r_survey.returncode == 0, r_survey.returncode
        assert "Found 2 open backlog item(s)" in r_survey.stdout, r_survey.stdout
        assert "1. Automated backlog progression" in r_survey.stdout, r_survey.stdout

    print("selftest ok")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
    else:
        main()
