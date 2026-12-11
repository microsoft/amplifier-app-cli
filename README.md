# Amplifier CLI

Command-line interface for the Amplifier AI-powered modular development platform.

Fresh sessions compose the external image capability below the selected root,
preserving explicit configuration, opt-outs and child restrictions. Saved session
plans receive no new defaults. See [image behavior](docs/INTERACTIVE_MODE.md) for
configuration and the [draft host contract](contracts/image-capability-host.v1.md)
for the intended boundaries and qualification limits. Composition does not
establish image-provider entitlement or authorize a paid request.

> **Note**: This is a **reference implementation** of an Amplifier CLI. It works with [amplifier-core](https://github.com/microsoft/amplifier-core) and demonstrates how to build a CLI around the kernel. You can use this as-is, fork it, or build your own CLI using the core.

## Installation

### For Users

```bash
# Try without installing
uvx --from git+https://github.com/microsoft/amplifier amplifier

# Install globally
uv tool install git+https://github.com/microsoft/amplifier
```

## Quick Start

```bash
# First-time setup — opens a combined dashboard to add providers,
# select a routing matrix, and verify configuration (auto-runs if no config)
amplifier init

# Tip: Set environment variables for faster setup
# export ANTHROPIC_API_KEY="your-key"
# The dashboard detects env vars and shows them as defaults

# Install shell completion (optional, one-time setup)
amplifier --install-completion

# Single command (uses anchors-amp-dev bundle by default)
amplifier run "Create a Python function to calculate fibonacci numbers"

# Single command via stdin (useful for scripts/pipelines)
echo "Summarize this spec" | amplifier run

# Interactive chat mode
amplifier

# Use specific bundle
amplifier run --bundle my-bundle "Your prompt"
```

**Environment variables**: `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `AZURE_OPENAI_API_KEY`, `GOOGLE_API_KEY` detected automatically during `amplifier init`.

## Add a Capability Behavior

Add a reusable capability to the CLI's existing host with `--app`. The behavior
is composed into every session without replacing the selected root bundle:

```bash
amplifier bundle add 'git+https://github.com/microsoft/amplifier-bundle-recipes@main#subdirectory=behaviors/recipes.yaml' --app
```

Register and select a user-owned complete root separately. The name is read
from bundle metadata unless you supply an optional `--name` alias:

```bash
amplifier bundle add 'git+https://github.com/org/my-host@main#subdirectory=bundle.md' --name my-host
amplifier bundle use my-host
```

The two visible built-in roots are `anchors` and `anchors-amp-dev`; neither
needs to be added. `anchors-amp-dev` is the default root when no bundle is selected.
`amplifier bundle use anchors` is sufficient when you want to select it
explicitly. When authoring a new root, use Anchors as its canonical base.
Other built-in aliases remain available by name and with `bundle list --all`;
saved selections and user-added bundles are unchanged.

## Commands

### Native MCP sessions

When a selected bundle includes `tool-mcp`, the CLI supplies terminal form/URL
handlers before module initialization. URL requests show the requesting server
and full URL; the CLI never opens or fetches it automatically. Forms are for
non-sensitive values only. Password/token fields are refused, and noninteractive
sessions decline requests rather than inventing consent.

The session's `mcp_operations` tool uses the same configured connections for
explicit Tasks, progress, Events and subscriptions. `task_get`, `task_input` and
`task_cancel` operate on session-owned handles; cancellation acknowledgement is
not a completed cancellation. `stream_read` drains a bounded observation buffer
and `stream_close` stops observation without cancelling remote work. Task handles
are persisted privately; streams are session-local and are not silently replayed.
For example, a fresh direct-tool session can inspect its configured servers:

```bash
amplifier tool invoke mcp_operations action=servers
```

Official MCP Skills additionally require the compatible shared `tool-skills`
policy module. Loading a skill or ordinary Full access does not grant execution:
the CLI asks for explicit content-bound consent at first execution and reuses it
while the source/account/manifest binding remains valid. Same-origin companions
remain ordinary reads; cross-origin resources require per-call consent. Policy
state lives beside native session data, not in model messages or telemetry.
In-process children that receive parent context inherit active origins and shared
revocation. The spawn adapter consumes the producer's host-only
`session_metadata.context_inherited` boolean, not requested depth or model text;
an explicit `false` starts independent policy. Missing or malformed legacy signals
retain conservative parent scope. The original transfer decision is saved
privately and never recomputed from a resumed child's own transcript or options.
Cold context-inheriting children and transcript forks retain origins but require
fresh execution consent.

These adapters do not add a general sandbox for arbitrary Python extensions.
Unknown executors and active-skill subprocess delegation are refused until an
appropriate host adapter exists. A missing/incompatible policy module prevents
activation rather than silently weakening enforcement. No default bundle, source
selection, or installed module version is changed by this integration.

### Passive CLI diagnosis

```bash
amplifier doctor                          # Short local-settings checklist
amplifier doctor --verbose                # Original technical report
amplifier doctor --format json            # Unchanged structured report
amplifier doctor --session <exact-id> --verbose  # Include that session's settings
```

Doctor reads installed distribution metadata and bounded settings files from the
current directory and Amplifier home. It does not resolve effective settings,
fetch/install dependencies, load credentials, mount modules, or repair anything.
The default checklist shows whether user, project and local settings could be
read. A session row appears only with `--session`, which selects this project's
exact session's saved settings, not its live state. Missing settings are optional.
AI connections and running sessions are not tested. `--verbose` shows technical
details and has no effect with `--format json`.
Existing-session state remains **unknown**, including when `--session` is used.
Exit codes: `0` collection complete, `1` partial/refused, `2` invalid arguments.
Partial means some collection was limited; refused means collection stopped.
Collection complete is not a health verdict or proof that Amplifier works.
The JSON report always marks health `not_assessed`; `issues` records collection
limits, not every possible environment defect.
The bounded diagnostic YAML parser intentionally accepts less syntax than the
runtime parser: aliases, explicit tags, and duplicate keys report
`unsupported_yaml`, not malformed `invalid_yaml`. This is a collection limit,
not an instruction to repair settings that the runtime accepts.

In technical text and JSON, declaration values and arbitrary names use
report-local equality refs. Scope, container/member and zero-based parsed-order
indices locate their declarations;
they do not establish precedence or serve as mutation selectors. Local paths
still identify the environment: review a report before sharing.

The installed console script and `python -m amplifier_app_cli doctor` take a
passive startup route, including launchers targeting the legacy
`amplifier_app_cli.main:main` entry. Python interpreter startup and its initial
import-cache handling are outside that guarantee; later application bytecode
is suppressed.
The passive route requires `doctor` as the exact first argument after the
launcher; preceding arguments do not take this route.
The lightweight console dispatcher avoids importing the full interactive CLI
implementation on that route. Explicit Python access to the public `cli`
export still initializes the ordinary Click group, regardless of process arguments.

For model-backed diagnosis inside an interactive CLI session, invoke the
packaged skill manually:

```text
/doctor
/doctor inspect my provider configuration
```

`/doctor` requests passive CLI inspection through the existing
**`app-cli:cli-doctor`** agent. Optional text is a natural-language request,
not shell commands or flags. The skill runs inline in the current session
and instructs the model to delegate to the existing agent's child session;
loading and delegation use model-backed tool calls, not deterministic dispatch.
By contrast, shell `amplifier doctor` is deterministic passive collection and
does not start an agent or model.

The packaged skill is available from discovered user-invocable metadata before
its body is loaded. Configured skill sources, including workspace and user
skills, can shadow the packaged `doctor` skill. The agent uses the report and
loads the existing `amplifier-config` skill when needed.
The agent's own child state is not proof of another session's live state.
Diagnosis does not authorize changes or live probes.

### Configuration Commands

```bash
# Bundle management (primary configuration method)
amplifier bundle current                              # Show active bundle
amplifier bundle use <name> [--local|--project|--global]  # Set active bundle
amplifier bundle list                                 # List available bundles
amplifier bundle show <name>                          # Show bundle details
amplifier bundle add <behavior-url> --app             # Add behavior to every session
amplifier bundle add <root-url> [--name alias]        # Register selectable root (name auto-derived)
amplifier bundle remove <name>                        # Unregister a bundle
amplifier bundle clear                                # Reset to default (anchors-amp-dev)

# Provider management
amplifier provider add <name> [--local|--project|--global]  # Add/configure a provider
amplifier provider list                                      # List configured providers
amplifier provider remove <name> [--scope]                   # Remove a provider
amplifier provider edit <name>                               # Edit provider configuration
amplifier provider test [<name>]                             # Test provider connectivity
amplifier provider manage                                    # Interactive provider dashboard

# Routing matrix management
amplifier routing list                                       # List available matrices
amplifier routing use <name> [--local|--project|--global]    # Select active matrix
amplifier routing show [<name>]                              # Show resolved roles for a matrix
amplifier routing manage                                     # Interactive routing dashboard

# Module management
amplifier module add <name> [--local|--project|--global]
amplifier module remove <name> [--scope]
amplifier module current
amplifier module list
amplifier module show <name>
amplifier module refresh [<name>] [--mutable-only]
amplifier module check-updates

# Source management
amplifier source add <id> <uri> [--local|--project|--global]
amplifier source remove <id> [--scope]
amplifier source list
amplifier source show <id>

# Notification settings (requires notify bundle)
amplifier notify status                              # Show current notification settings
amplifier notify desktop --enable [--scope]          # Enable desktop/terminal notifications
amplifier notify desktop --disable [--scope]         # Disable desktop notifications
amplifier notify ntfy --enable --topic <topic>       # Enable ntfy.sh push notifications
amplifier notify ntfy --disable [--scope]            # Disable push notifications
amplifier notify reset --all [--scope]               # Clear all notification settings

```

**Note on `extra_request_params`:** some provider modules support an
`extra_request_params` key inside a provider's `config` block -- a raw,
user-owned dict of request parameters merged verbatim into every API call
for options the module doesn't wrap itself. It is entirely your
responsibility to maintain by hand in `settings.yaml`; config tooling
(`provider add`/`provider edit`/`provider manage`) round-trips it untouched
across reconfigures but never prompts for it, displays it in the wizard, or
validates its contents.

Optional settings-only `auto_continue` overrides for truncated responses are
also preserved verbatim across reconfiguration, including `false`. If absent,
the CLI leaves the key unset so the provider's runtime default applies.

### Session Commands

```bash
# New sessions
amplifier run "prompt"                    # Single-shot (auto-persists, shows ID)
amplifier                                 # Interactive (auto-generates ID)

# Runtime overrides (highest priority, override all config levels)
amplifier run -p anthropic "prompt"              # Use specific provider
amplifier run -m claude-sonnet-4-5 "prompt"      # Use specific model
amplifier run --max-tokens 500 "prompt"          # Limit output tokens
amplifier run -p openai -m gpt-5.2 --max-tokens 1000 "prompt"  # Combine flags

# Resume workflows
amplifier continue                        # Resume most recent (interactive)
amplifier continue "new prompt"           # Resume most recent (single-shot)
amplifier run --resume <id> "prompt"      # Resume specific session
echo "prompt" | amplifier continue        # Resume via Unix pipe

# Session management
amplifier session list                    # Recent sessions
amplifier session show <id>               # Session details
amplifier session resume <id>             # Resume specific (interactive)
amplifier session delete <id>             # Delete session
amplifier session cleanup [--days N]      # Clean up old sessions
```

### Conversational Single-Shot Workflows

**Build context across multiple commands:**

```bash
# Question 1: Start conversation
$ amplifier run "What's the weather in Seattle?"
Session ID: a1b2c3d4
[Response about Seattle weather]

# Question 2: Follow-up with context
$ amplifier continue "And what about tomorrow?"
✓ Resuming most recent session: a1b2c3d4
  Messages: 2
[Response with context from previous question]

# Question 3: Continue the thread
$ amplifier continue "Should I bring an umbrella?"
✓ Resuming most recent session: a1b2c3d4
  Messages: 4
[Response informed by entire weather conversation]
```

**Unix piping with context:**

```bash
# Initial question
$ amplifier run "Analyze this log file structure"
Session ID: e5f6g7h8
[Analysis]

# Follow-up via pipe
$ cat errors.log | amplifier continue
✓ Resuming most recent session: e5f6g7h8
  Messages: 2
[Analysis of errors with context from previous conversation]
```

**Resume specific conversation:**

```bash
# List your sessions
$ amplifier session list
Recent Sessions:
  a1b2c3d4  2024-11-10 14:30  6 messages  # Weather conversation
  e5f6g7h8  2024-11-10 12:15  4 messages  # Log analysis

# Resume the weather conversation specifically
$ amplifier run --resume a1b2c3d4 "What about next week?"
✓ Resuming session: a1b2c3d4
  Messages: 6
[Response with full weather conversation context]
```

### Tool Commands

```bash
# List tools available in the active bundle (shows actual tool names)
amplifier tool list                               # Table format (mounts tools)
amplifier tool list --modules                     # Show module names (fast, no mount)
amplifier tool list --bundle my-bundle            # Specify bundle
amplifier tool list --output json                 # JSON format

# Show details about a specific tool
amplifier tool info <tool-name>                   # Show tool info
amplifier tool info read_file --bundle my-bundle  # With specific bundle
amplifier tool info --module tool-filesystem      # Show module info (fast)

# Invoke a tool directly with arguments
amplifier tool invoke read_file file_path=/tmp/test.txt
amplifier tool invoke bash command="ls -la"
amplifier tool invoke web_fetch url="https://example.com"
```

**Note**: Tool modules (e.g., `tool-filesystem`) expose multiple actual tools (e.g., `read_file`, `write_file`, `edit_file`). Use `amplifier tool list` to see actual tool names, or `--modules` for a fast module-level view.

### Utility Commands

```bash
amplifier init                                     # First-time setup (combined dashboard)
amplifier update [--check-only] [--force] [-y]    # Update Amplifier and modules
amplifier --install-completion                     # Set up tab completion
amplifier --version                                # Show version
amplifier --help                                   # Show help
```

**Update command options**:
- `--check-only`: Check for updates without installing
- `--force`: Force update all sources (skip update detection)
- `-y, --yes`: Skip confirmation prompts
- `--verbose`: Show detailed multi-line output per source (default: concise one-line format)

To skip the automatic startup update check for one process:

```bash
AMPLIFIER_SKIP_STARTUP_UPDATE_CHECK=1 amplifier run "your prompt"
```

Only the exact value `1` enables this opt-out. The startup checker returns before
reading update settings, contacting update sources or writing the last-check
timestamp. It does not modify saved settings or disable explicit
`amplifier update` commands. Other startup activity is unchanged; this is not a
general read-only or installation-isolation mode.

## Shell Completion

Enable tab completion with one command. Amplifier automatically installs completion for standard shell setups.

### One-Command Installation

```bash
amplifier --install-completion
```

**What happens**:
1. Detects your shell (bash, zsh, or fish) from `$SHELL`
2. **Automatically appends** the completion line to your shell config:
   - Bash: `~/.bashrc`; an existing profile-only setup keeps `~/.bash_profile`
   - Zsh: `~/.zshrc`
   - Fish: `~/.config/fish/completions/amplifier.fish`
3. Checks if already installed (safe to run multiple times)
4. Falls back to manual instructions if custom configuration detected

**Output (standard setup)**:
```
Detected shell: bash
✓ Added completion to /home/user/.bashrc

To activate:
  source ~/.bashrc

Or start a new terminal.
```

**Output (already installed)**:
```
Detected shell: bash
✓ Completion already configured in /home/user/.bashrc
```

### Command and Local Value Completion

Once active, tab completion works throughout the CLI:

```bash
amplifier bun<TAB>         # Completes to "bundle"
amplifier bundle u<TAB>    # Completes to "use"
amplifier bundle use <TAB> # Shows local available bundles
amplifier run --<TAB>      # Shows all options
```

Amplifier supports Bash, Zsh, and Fish, not PowerShell. In addition to command
names, flags, and fixed choices, it suggests locally known top-level bundle
names, configured provider instance names, and the newest 100 matching
top-level sessions for the current project. Lookup is
read-only and local: it does not fetch bundles, initialize providers, call
model/provider APIs, or inspect session transcript/event content. Suggestions
are advisory; unknown bundle, provider, and session values remain valid command
input where the command normally accepts them.

Your shell controls the completion menu and key behavior. This is separate from
the interactive `ui.slash_popup.enabled` setting below. Zsh users must enable
the standard `compinit` setup in `.zshrc`; the installer does not add it.
Use the printed `source` command for the current terminal. Automatic loading
in a new Bash terminal depends on that terminal reading the selected startup
file; login-shell setups may need to source `.bashrc` from their profile.
Nested bundle names, URIs, and names containing shell-special characters can
still be entered manually. The installer preserves user-written Fish
completion files and offers a temporary `| source` command instead of
overwriting them.

## Interactive Slash Completion

Inside an interactive Amplifier session, typing a leading `/` automatically
opens command menus and known argument-choice menus; `Tab` completes commands
and their currently available arguments. The menu includes short descriptions
and is based on the mounted providers, modes, skills, and live configuration
captured before the prompt opens.

- `Tab` completes the unambiguous part whether or not a menu is open: one
  match is accepted with its trailing space; several matches extend their
  shared prefix and remain unselected. Repeating `Tab` does not cycle choices.
- `Up`/`Down` and `Shift-Tab` select an open menu item. `Tab`, `Enter`, or
  `Space` accepts an explicitly selected item without submitting the prompt.
- `Enter` accepts an exact command name (or one unique command match). For an
  ambiguous command prefix it keeps the menu open and asks you to type more or
  choose. An unselected argument menu always submits the exact text you typed.
- `Esc` cancels an open menu and restores the text from before completion.
- For example, with `/product-council`, `/product-council-here`, and
  `/provider` available, `/p` + `Tab` becomes `/pro`; `/pro` + `Tab` remains
  `/pro` until you type more or select a choice. `/provider ` + `Tab` opens
  its known argument choices.
- `/exit` ends the interactive session; `/quit` is an alias. Neither accepts
  arguments.

Automatic slash menus are on by default. To disable all automatic command and
argument popups,
add this to `~/.amplifier/settings.yaml`:

```yaml
ui: {slash_popup: {enabled: false}}
```

`Tab` completion, including command arguments and aliases, remains available.
`enabled` must be the YAML boolean `false`, not the string `"false"`. The
setting applies to fresh and resumed interactive sessions started after the
change; restart the interactive session to pick it up.

Completion is available for built-in slash commands, provider and mode
controls, `/config` verbs/flags, user-invocable skills and their declared
literal arguments, and `/goal` controls. The catalog is conditional on the
commands, modes, skills, and providers mounted in the live session. Free-form
prompt text, goal conditions, and file/path arguments are intentionally not
guessed.

## Architecture

This CLI is built on top of amplifier-core and provides:

- **Bundle system** - Composable configuration packages (via amplifier-foundation)
- **Settings management** - Three-scope configuration (local/project/global via amplifier-config)
- **Module resolution** - Module source resolution for tools, providers, hooks
- **Session storage** - Project-scoped session persistence with multi-turn sub-session resumption
- **Agent delegation** - Spawn and resume sub-sessions for iterative collaboration with specialized agents
- **Interactive mode** - REPL with slash commands
- **Key management** - Secure API key storage


## Supported Providers

- **Anthropic Claude** - Recommended, most tested (Sonnet, Opus models)
- **OpenAI** - Good alternative (GPT-4o, GPT-4o-mini, o1 models)
- **Azure OpenAI** - Enterprise users with Azure subscriptions
- **Google Gemini** - Google's AI models with large context windows (Gemini 2.5 Flash, Pro)
- **Ollama** - Local, free, no API key needed

### Provider sources

`amplifier provider add …` pins the canonical module source for each
first-party provider (for example, the OpenAI provider resolves to
`git+https://github.com/microsoft/amplifier-module-provider-openai@main`).
Existing installations inherit these canonical URIs at runtime as well, so
fresh environments download the provider code via **uv** automatically. No
manual source overrides are required for the built-in providers.

### Configuring multiple instances of the same provider

You can configure more than one instance of the same provider type — for
example, two Anthropic accounts/tiers, each with its own API key.

1. Run the wizard: `amplifier init` (or `amplifier provider manage` in an
   existing project).
2. Pick your scope first (`[w]`): `global` (your defaults everywhere),
   `project` (team-shared, committed to git), or `local` (this machine only,
   gitignored).
3. Add your first instance (`[a]` → provider type, e.g. Anthropic), give it
   an id (e.g. `anthropic-standard`), and let the wizard pick up its key from
   the environment (e.g. `ANTHROPIC_API_KEY`) if it's already set.
4. Add a second instance of the same type (`[a]` again) with a **different**
   id (e.g. `anthropic-fable`). The wizard detects that the default
   credential is already claimed and asks which env var this instance should
   use instead — it will offer an already-set, unclaimed env var (e.g.
   `ANTHROPIC_FABLE_API_KEY`) as the default, or suggest a name you can
   accept or edit.
5. Use `[p]` (Reorder priorities) to control which instance is used by
   default.

Each instance keeps its own real, named credential — never a shared or
overwritten key, and never a plaintext secret in `settings.yaml` (real values
live only in `~/.amplifier/keys.env`). Editing an instance later and keeping
its existing key won't reset it back to a shared default.

## Development

### Prerequisites

- Python 3.11+
- [UV](https://github.com/astral-sh/uv) package manager

### Setup

```bash
cd amplifier-app-cli
uv pip install -e .
uv run pytest
```

### Project Structure

```
amplifier_app_cli/
├── commands/          # CLI command implementations (provider, bundle, init, logs, setup)
├── data/
│   └── context/       # Bundled context files
├── lib/               # Shared libraries
│   └── mention_loading/ # @mention expansion system
├── utils/             # Utility functions
├── banners/           # Banner art
├── paths.py           # Path configuration and factory functions
├── key_manager.py     # API key management
├── provider_manager.py # Provider configuration
├── module_manager.py  # Module management
├── session_store.py   # Session persistence (transcript, metadata, state)
├── session_spawner.py # Agent delegation (spawn and resume sub-sessions)
├── agent_config.py    # Agent configuration utilities
└── main.py            # CLI entry point

toolkit/               # Standalone scenario tool utilities (at repo root)
├── utilities/         # Structural utilities (file ops, progress, validation)
├── examples/          # Example tools (tutorial_analyzer)
└── templates/         # Tool templates
```

**Note**: Core functionality provided by libraries:
- `amplifier-foundation` - Bundle loading and composition (primary)
- `amplifier-config` - Settings management

## Documentation

**CLI-Specific Docs** (in this repo):
- [Agent Delegation](docs/AGENT_DELEGATION_IMPLEMENTATION.md) - Sub-session spawning and resumption
- [Context Loading](docs/CONTEXT_LOADING.md) - @mention system implementation
- [Interactive Mode](docs/INTERACTIVE_MODE.md) - REPL and slash commands
- [Architectural Decisions](docs/decisions/) - ADRs for major design choices

**Authoritative Guides** (external, maintained in library repos):
- **→ [Bundle Guide](https://github.com/microsoft/amplifier-foundation/blob/main/docs/BUNDLE_GUIDE.md)** - Creating and managing bundles
- **→ [User Onboarding](https://github.com/microsoft/amplifier/blob/main/docs/USER_ONBOARDING.md)** - Complete user guide and reference

**Toolkit** (for building sophisticated tools):

## Contributing

> [!NOTE]
> This project is not currently accepting external contributions, but we're actively working toward opening this up. We value community input and look forward to collaborating in the future. For now, feel free to fork and experiment!

Most contributions require you to agree to a
Contributor License Agreement (CLA) declaring that you have the right to, and actually do, grant us
the rights to use your contribution. For details, visit [Contributor License Agreements](https://cla.opensource.microsoft.com).

When you submit a pull request, a CLA bot will automatically determine whether you need to provide
a CLA and decorate the PR appropriately (e.g., status check, comment). Simply follow the instructions
provided by the bot. You will only need to do this once across all repos using our CLA.

This project has adopted the [Microsoft Open Source Code of Conduct](https://opensource.microsoft.com/codeofconduct/).
For more information see the [Code of Conduct FAQ](https://opensource.microsoft.com/codeofconduct/faq/) or
contact [opencode@microsoft.com](mailto:opencode@microsoft.com) with any additional questions or comments.

## Trademarks

This project may contain trademarks or logos for projects, products, or services. Authorized use of Microsoft
trademarks or logos is subject to and must follow
[Microsoft's Trademark & Brand Guidelines](https://www.microsoft.com/legal/intellectualproperty/trademarks/usage/general).
Use of Microsoft trademarks or logos in modified versions of this project must not cause confusion or imply Microsoft sponsorship.
Any use of third-party trademarks or logos are subject to those third-party's policies.
