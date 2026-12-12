# Interactive Mode Guide

Interactive chat mode with slash commands for controlling execution, saving work, and managing sessions.

## Overview

Interactive mode starts a chat session where you compose prompts, switch runtime modes (plan, brainstorm, debug, etc.), and manage session state via slash commands.

```bash
amplifier run --mode chat
# Or simply with no prompt:
amplifier run
```

Within an interactive session, you compose prompts and issue slash commands. Runtime mode switching is provided by the [`amplifier-bundle-modes`](https://github.com/microsoft/amplifier-bundle-modes) bundle (`/mode <name>`, `/modes`, `/mode off`); other commands are app-CLI built-ins documented below.

Background errors during initialization, input, or cleanup produce bounded
diagnostics without opening a second prompt that asks you to press Enter.
Diagnostics show the exception type and source-frame locations; arbitrary error
messages and task details are withheld. Repeated errors are counted, and queue
overflow is reported. This reports errors; it does not repair SDK cleanup failures.

## Slash Commands

| Command | Purpose | Notes |
|---------|---------|-------|
| `/save [file]` | Save transcript | To session directory |
| `/clear` | Clear history | Keeps session active |
| `/status` | Show session info | Active mode, message count, tools count |
| `/tools` | List tools | Shows loaded capabilities |
| `/config` | Show configuration | Full mount plan |
| `/help` | List commands | Quick reference |
| `/exit` | Exit this session | No arguments |
| `/quit` | Exit this session | Alias for `/exit`; no arguments |
| Ctrl-C | Interrupt execution | During an active turn |
| `/modes` | List available modes (from `amplifier-bundle-modes`) | |
| `/mode <name>` | Activate a runtime mode | Mode name or shortcut |
| `/mode off` | Deactivate the current mode | |

The app-CLI built-ins shown above are available in every interactive session.
The `/mode*` commands come from `amplifier-bundle-modes` when that bundle is
composed into your active configuration (which is the case for every standard
amplifier bundle).

## Slash Completion

Typing a leading `/` opens command and known argument-choice menus
automatically. `Tab` has the same prefix behavior whether a menu is already
open or not: it accepts one match, or extends every matching value's literal
shared prefix and leaves the menu unselected. It does not cycle an unselected
menu. Use `Up`/`Down` or `Shift-Tab` to preview a choice; `Tab`, `Enter`, or
`Space` then accepts that explicit choice without submitting the prompt.

For command names, unselected `Enter` accepts an exact match (case
insensitively) or one unique match. An ambiguous prefix remains open with a
short “Type more or choose” hint. For arguments, suggestions are advisory:
unselected `Enter` always submits the exact current line, including partial,
custom, quoted, multiword, or trailing-space arguments. This is also true
after opening an argument menu manually with automatic popups disabled.

For example, if `/product-council`, `/product-council-here`, and `/provider`
are available, `/p` then `Tab` becomes `/pro`. A second `Tab` leaves `/pro`
unselected because the names are still ambiguous. A real `/p` alias is an
exact shorter command and prevents that extension; `Enter` accepts it with a
space. The available command catalog is conditional on the built-ins and
currently mounted modes, skills, and providers.
To disable only the automatic popup, add this to `~/.amplifier/settings.yaml`:

```yaml
ui: {slash_popup: {enabled: false}}
```

The default is enabled; this disables every automatic command and argument
popup (manual `Tab` remains available). `enabled` must be the YAML boolean `false`, not the
string `"false"`. The setting takes effect for fresh and resumed interactive
sessions started after the change; restart the session to apply it.

This experiment opens menus on text insertion, not deletion: `Backspace`
closes an open menu until you type again or press `Tab`.

## Runtime Modes

Runtime modes are runtime behavior overlays that modify how the assistant operates — restricting tools, contributing context, agents, or skills, and gating destructive actions. Plan mode is a common built-in:

```bash
> /mode plan
✓ Mode 'plan' activated

> Analyze auth system and suggest improvements
[AI analyzes without changes — writes blocked]

> /mode off
✓ Mode cleared

> Implement the improvements
[AI now makes changes]
```

See [`amplifier-bundle-modes`](https://github.com/microsoft/amplifier-bundle-modes) for the full list of built-in modes (`plan`, `careful`, `explore`, etc.) and how to author your own.

## Command Details

**/save — Persist Transcript**:
```bash
> /save auth_refactor.json
✓ Saved to ~/.amplifier/projects/<project>/sessions/<session-id>/auth_refactor.json
```

**Saves**: All messages, session config with known credential keys redacted, and
timestamp. **Location**: Session directory `~/.amplifier/projects/<project>/sessions/<session-id>/`.
This JSON export is separate from the native session files used for resume and
does not replace them. Exported credentials are not reusable; use the configured
credential sources when restoring configuration elsewhere. Redaction uses known
key names; arbitrary environment-variable names, credential-bearing URLs, and
message text may still contain sensitive information. Review an export before
sharing it.

**/clear — Reset Context**:
Clears conversation history, session stays active. Use when switching topics or context grows too large.

**/status — Session Information**:
```bash
> /status
Mode: plan | Messages: 42 | Providers: anthropic | Tools: 8
```

**/tools — Capability Discovery**:
```bash
> /tools
filesystem - File operations
bash       - Shell commands
web        - Web search/fetch
task       - Agent delegation
```

### Shared image capability

Fresh bundle resolution composes the external
[`imagegen` behavior](https://github.com/microsoft/amplifier-bundle-imagegen/blob/main/behaviors/imagegen.yaml),
not its root bundle. It supplies defaults below your selected root; explicit
app bundles compose later. Existing `overrides.tool-image.config` and
`modules.tools` settings still apply, including an explicit backend or
`allow_paid: false`. The CLI does not choose an image account or model.

To remove the image tool from the current session, use the ordinary tool
disable control:

```text
/config tools disable image_generate
/config save --scope project
```

The saved opt-out uses the existing generic settings shape:

```yaml
configurator:
  disabled:
    tools:
      - image_generate
```

This unmounts the tool during session initialization; it does not prevent bundle
download or remove the shared guidance. Use `/config tools enable image_generate`
to re-enable it in the current session and save again if desired. Removing a
manually added imagegen entry from `bundle.app` alone is **not** an opt-out from
the default capability. There is no separate image menu or wizard.

Saved sub-session mount plans are not freshly composed and receive no new
image behavior or defaults on resume. Composition by itself is not proof of
provider entitlement or successful image generation.

## Usage Patterns

### Pattern 1: Safe Code Review

```bash
> /mode plan
✓ Mode 'plan' activated

> Analyze this codebase for security vulnerabilities
[AI provides analysis]

> Show me the top 3 most critical issues
[AI explains issues]

> /mode off
✓ Mode cleared

> Fix the SQL injection vulnerability in auth.py
[AI makes the fix]
```

### Pattern 2: Iterative Refactoring

```bash
> /mode plan
> Review the payment processing module for improvement opportunities
[AI provides recommendations]

> /save payment_analysis.json
✓ Transcript saved

> /mode off
> Implement recommendation #1: Extract payment validation
[AI makes changes]

> /status
Mode: off | Messages: 15 | ...

> /mode plan
> Review the changes we just made
[AI analyzes recent changes]
```

### Pattern 3: Multi-Session Work

**Session 1: Planning**
```bash
> /mode plan
> Create a plan for migrating to the new API
[AI creates detailed plan]

> /save api_migration_plan.json
✓ Transcript saved
> /exit
```

**Session 2: Resume and Implement**
```bash
# Resume the most recent session
$ amplifier continue
Resuming session: a1b2c3d4
Messages: 5

> Implement step 1 of the migration plan
[AI implements with full context]

> /save api_migration_progress.json
```

**Alternative: Resume specific session**
```bash
$ amplifier session list
Recent Sessions:
  a1b2c3d4  5 messages
  e5f6g7h8  12 messages

$ amplifier session resume a1b2c3d4
# Or use: amplifier continue
```

### Pattern 4: Tool Discovery

```bash
> /tools
Available Tools:
  filesystem, bash, web, task

> /config
[Shows the full mount plan including providers, tools, agents]

> Use the web tool to fetch documentation from anthropic.com
[AI uses web tool]
```

## Tips & Best Practices

### When to Use Plan Mode

**Good candidates:**
- Large codebase reviews
- Architecture analysis
- Security audits
- Refactoring planning
- Exploring unfamiliar code

**Not needed for:**
- Small, focused changes
- Well-understood modifications
- Following existing patterns

### Managing Context Effectively

**Context grows with messages:**
- Every message adds to context
- Large context = slower responses + higher cost
- Use `/clear` when switching topics

**Save before clearing:**
```bash
> /save before_clear.json
> /clear
# Now start fresh
```

### Organizing Transcripts

**Naming convention suggestions:**
```bash
/save feature_name.json          # Feature work
/save bug_fix_issue_123.json     # Bug fixes
/save review_module_name.json    # Code reviews
/save planning_migration.json    # Planning sessions
```

Saved to session directory at `~/.amplifier/projects/<project>/sessions/<session-id>/`.

### Interactive Mode vs Single Mode

**Use interactive mode when:**
- Iterative development
- Need to adjust mid-task
- Want to review before proceeding
- Working on complex, multi-step tasks

**Use single mode when:**
- One-off commands
- Scripting / automation
- Simple, well-defined tasks

```bash
# Single shot:
amplifier run "Reply with just OK"

# Interactive:
amplifier run --mode chat
```

## Advanced: Bundle-Based Interactive Sessions

You can start interactive sessions with specific bundles:

```bash
# Use a specific bundle
amplifier run --bundle dev --mode chat
```

See:
- [Bundle Guide](https://github.com/microsoft/amplifier-foundation/blob/main/docs/BUNDLE_GUIDE.md) — bundle composition and structure
- [Modes Bundle](https://github.com/microsoft/amplifier-bundle-modes) — the runtime modes system

## Troubleshooting

### "Command not found"

Slash commands only work in interactive chat mode:

```bash
# ✗ Won't work
amplifier run "/mode plan analyze this code"

# ✓ Works
amplifier run --mode chat
> /mode plan
> analyze this code
```

### Transcript not saving

Check permissions on the session directory:

```bash
ls -ld ~/.amplifier/projects/<project>/sessions/<session-id>/
```

### Plan mode not blocking writes

Check `/tools` output to verify filesystem/bash tools are loaded. Confirm `amplifier-bundle-modes` is composed into your active bundle (it is, in every standard amplifier bundle). Verify with `/config`.

## Note: Legacy `/think` and `/do` Commands

Previous documentation referenced `/think` and `/do` as plan-mode toggles. These have been replaced by the unified runtime modes system (`/mode plan` and `/mode off`) provided by `amplifier-bundle-modes`. The legacy commands are no longer wired into the CLI.
