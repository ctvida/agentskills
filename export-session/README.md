# export-session (setup)

Runtime behaviour is in `SKILL.md`. This file is for a human installing the
skill, and is deliberately kept out of `SKILL.md` so it does not load into an
agent's context on every invocation.

## Installation

1. **Copy the skill to your global skills directory:**
   ```bash
   cp -r <path-to-export-session> ~/.claude/skills/export-session
   ```
   Where `<path-to-export-session>` is the directory containing this SKILL.md and the `scripts/` folder.

2. **Make scripts executable:**
   ```bash
   chmod +x ~/.claude/skills/export-session/scripts/*.sh
   chmod +x ~/.claude/skills/export-session/scripts/*.py
   ```

3. **Verify installation:**
   - Restart Claude Code or reload skills: `/reload-plugins` or `/plugin`
   - Type `/export-session --help` to test
   - Should display usage without errors

4. **Optional: Configure model** (if not using claude -p)
   ```bash
   # For omlx/MLX (Mac):
   export CLAUDE_EXPORT_MODEL="omlx://Ornith-1.0-9B-4bit"

   # For Ollama:
   export CLAUDE_EXPORT_MODEL="ollama://mistral"

   # For OpenRouter:
   export OPENROUTER_API_KEY="your-key"
   export CLAUDE_EXPORT_MODEL="openrouter://meta-llama/llama-2-7b-chat:free"
   ```

## Model selection

The skill picks the fastest, cheapest available option. If `agy` CLI is available,
it defaults to `gemini-4-hydrogen-low` (the `DEFAULT_GEMINI` constant in `scripts/session-exporter.py`;
`agy models` lists the current ids), which avoids burning Claude subscription limits.
If agy no longer knows the model, the retry takes the same tier from `agy models`; if agy is out of quota, it retries on Haiku. In Claude Code without `agy`,
it falls back to `claude -p` (Haiku).

Override per-command via `--model` or globally via `CLAUDE_EXPORT_MODEL`:

```bash
export-session --model gemini-4
export-session --model claude-p-haiku

export CLAUDE_EXPORT_MODEL="gemini-4-hydrogen-low"
export CLAUDE_EXPORT_MODEL="claude-p-haiku"
export CLAUDE_EXPORT_MODEL="omlx://Ornith-1.0-9B-4bit"   # local omlx server, localhost:8000 (OMLX_URL)
export CLAUDE_EXPORT_MODEL="claude-p-sonnet"            # claude-p-haiku too; both spend the session limit
export CLAUDE_EXPORT_MODEL="ollama://mistral"
export CLAUDE_EXPORT_MODEL="openrouter://meta-llama/llama-2-7b-chat:free"
```

## Redaction

Terms listed in `~/.agents/redact-terms.txt` are replaced with `[REDACTED]`
before the file is written. One term per line, `#` comments ignored. Override
the path with `EXPORT_SESSION_REDACT_FILE`. If the file is absent nothing is
redacted and the run says so on stderr. The terms are deliberately not stored
in this skill, which is synced across machines.
