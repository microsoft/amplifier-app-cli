"""Tests for interactive management commands (Tasks 1-4).

Tests provider manage, routing manage, init dashboard, and first-run updates.
"""

from pathlib import Path
from unittest.mock import patch

import yaml
from click.testing import CliRunner

from amplifier_app_cli.lib.settings import AppSettings, SettingsPaths


def _make_settings(tmp_path: Path) -> AppSettings:
    """Create AppSettings with isolated paths for testing."""
    paths = SettingsPaths(
        global_settings=tmp_path / "global" / "settings.yaml",
        project_settings=tmp_path / "project" / "settings.yaml",
        local_settings=tmp_path / "local" / "settings.local.yaml",
    )
    return AppSettings(paths=paths)


def _seed_provider(
    settings: AppSettings,
    module: str,
    config: dict,
    priority: int = 1,
    provider_id: str | None = None,
) -> None:
    """Seed a provider entry into global settings for testing."""
    entry = {
        "module": module,
        "config": {**config, "priority": priority},
    }
    if provider_id is not None:
        entry["id"] = provider_id
    settings.set_provider_override(entry, scope="global")


def _make_matrix_dir(tmp_path: Path) -> Path:
    """Create a mock routing matrix cache directory with matrix files."""
    cache_dir = (
        tmp_path / "cache" / "amplifier-bundle-routing-matrix-abc123" / "routing"
    )
    cache_dir.mkdir(parents=True)

    balanced = {
        "name": "balanced",
        "description": "Quality/cost balance for mixed workloads.",
        "updated": "2026-02-28",
        "roles": {
            "coding": {
                "description": "Code generation",
                "candidates": [
                    {"provider": "anthropic", "model": "claude-sonnet-*"},
                    {"provider": "openai", "model": "gpt-5.*"},
                ],
            },
            "fast": {
                "description": "Quick tasks",
                "candidates": [
                    {"provider": "anthropic", "model": "claude-haiku-*"},
                    {"provider": "openai", "model": "gpt-5-mini"},
                ],
            },
        },
    }
    (cache_dir / "balanced.yaml").write_text(yaml.dump(balanced))

    economy = {
        "name": "economy",
        "description": "Cost-optimized routing.",
        "updated": "2026-02-28",
        "roles": {
            "coding": {
                "description": "Code generation",
                "candidates": [
                    {"provider": "openai", "model": "gpt-4.*"},
                ],
            },
        },
    }
    (cache_dir / "economy.yaml").write_text(yaml.dump(economy))

    return tmp_path / "cache"


# ============================================================
# Task 1: provider manage
# ============================================================


class TestProviderManage:
    """Tests for `amplifier provider manage` command."""

    def test_provider_manage_command_exists(self):
        """manage should be registered on the provider group."""
        from amplifier_app_cli.commands.provider import provider

        command_names = [c.name for c in provider.commands.values()]
        assert "manage" in command_names

    def test_provider_manage_loop_displays_no_providers(self, tmp_path):
        """With no providers, manage loop should show 'No providers configured'."""
        from amplifier_app_cli.commands.provider import provider_manage_loop

        settings = _make_settings(tmp_path)

        # Capture output by using Rich Console with string IO
        from io import StringIO

        from rich.console import Console

        output = StringIO()
        test_console = Console(file=output, force_terminal=False)

        with patch("amplifier_app_cli.commands.provider.console", test_console):
            with patch("amplifier_app_cli.commands.provider.Prompt") as MockPrompt:
                # Simulate user pressing 'd' for done immediately
                MockPrompt.ask.return_value = "d"
                provider_manage_loop(settings)

        rendered = output.getvalue()
        assert "No providers configured" in rendered

    def test_provider_manage_loop_displays_providers(self, tmp_path):
        """With providers configured, manage loop should show them in a table."""
        from amplifier_app_cli.commands.provider import provider_manage_loop

        settings = _make_settings(tmp_path)
        _seed_provider(
            settings,
            "provider-anthropic",
            {"default_model": "claude-sonnet-4-6"},
            priority=1,
        )
        _seed_provider(
            settings,
            "provider-openai",
            {"default_model": "gpt-4o"},
            priority=2,
        )

        from io import StringIO

        from rich.console import Console

        output = StringIO()
        test_console = Console(file=output, force_terminal=False)

        with patch("amplifier_app_cli.commands.provider.console", test_console):
            with patch("amplifier_app_cli.commands.provider.Prompt") as MockPrompt:
                MockPrompt.ask.return_value = "d"
                provider_manage_loop(settings)

        rendered = output.getvalue()
        assert "anthropic" in rendered.lower()
        assert "openai" in rendered.lower()

    def test_provider_manage_loop_shows_star_for_primary(self, tmp_path):
        """Primary provider (lowest priority) should have star marker."""
        from amplifier_app_cli.commands.provider import provider_manage_loop

        settings = _make_settings(tmp_path)
        _seed_provider(
            settings,
            "provider-anthropic",
            {"default_model": "claude-sonnet-4-6"},
            priority=1,
        )
        _seed_provider(
            settings,
            "provider-openai",
            {"default_model": "gpt-4o"},
            priority=2,
        )

        from io import StringIO

        from rich.console import Console

        output = StringIO()
        test_console = Console(file=output, force_terminal=False)

        with patch("amplifier_app_cli.commands.provider.console", test_console):
            with patch("amplifier_app_cli.commands.provider.Prompt") as MockPrompt:
                MockPrompt.ask.return_value = "d"
                provider_manage_loop(settings)

        rendered = output.getvalue()
        assert "★" in rendered

    def test_provider_manage_cli_invocation(self, tmp_path):
        """CLI command `provider manage` should invoke the manage loop."""
        from amplifier_app_cli.commands.provider import provider

        settings = _make_settings(tmp_path)
        runner = CliRunner()
        with (
            patch(
                "amplifier_app_cli.commands.provider._get_settings",
                return_value=settings,
            ),
            patch("amplifier_app_cli.commands.provider._ensure_providers_ready"),
        ):
            result = runner.invoke(provider, ["manage"], input="d\n")

        assert result.exit_code == 0, f"Output: {result.output}"
        assert "No providers configured" in result.output

    # --------------------------------------------------------
    # Scope integration tests (task-2-provider-manage-scope)
    # --------------------------------------------------------

    def test_scope_indicator_displayed(self, tmp_path):
        """Scope indicator should appear even when no providers are configured."""
        from amplifier_app_cli.commands.provider import provider_manage_loop

        settings = _make_settings(tmp_path)
        # No providers seeded — indicator must still appear (Issue 1 compliance)

        from io import StringIO

        from rich.console import Console

        output = StringIO()
        test_console = Console(file=output, force_terminal=False)

        with (
            patch("amplifier_app_cli.commands.provider.console", test_console),
            patch("amplifier_app_cli.commands.provider.Prompt") as MockPrompt,
        ):
            MockPrompt.ask.return_value = "d"
            provider_manage_loop(settings)

        rendered = output.getvalue()
        # "Saving to" is emitted by print_scope_indicator for every scope value
        assert "Saving to" in rendered

    def test_scope_option_has_help_text(self):
        """--scope option on provider manage should have a help string."""
        import click

        from amplifier_app_cli.commands.provider import provider_manage

        scope_param = next(
            (p for p in provider_manage.params if p.name == "scope"), None
        )
        assert scope_param is not None, "--scope option not found on provider_manage"
        assert isinstance(scope_param, click.Option), "--scope should be a click.Option"
        assert scope_param.help, "--scope option is missing a help string"
        assert "scope" in scope_param.help.lower(), (
            f"help text '{scope_param.help}' does not mention 'scope'"
        )

    def test_scope_param_accepted(self, tmp_path):
        """provider_manage_loop should accept a scope parameter."""
        from amplifier_app_cli.commands.provider import provider_manage_loop

        settings = _make_settings(tmp_path)

        from io import StringIO

        from rich.console import Console

        output = StringIO()
        test_console = Console(file=output, force_terminal=False)

        with (
            patch("amplifier_app_cli.commands.provider.console", test_console),
            patch("amplifier_app_cli.commands.provider.Prompt") as MockPrompt,
        ):
            MockPrompt.ask.return_value = "d"
            # Should not raise - scope param should be accepted
            provider_manage_loop(settings, scope="project")

    def test_scope_return_value(self, tmp_path):
        """provider_manage_loop should return the current scope."""
        from amplifier_app_cli.commands.provider import provider_manage_loop

        settings = _make_settings(tmp_path)

        from io import StringIO

        from rich.console import Console

        output = StringIO()
        test_console = Console(file=output, force_terminal=False)

        with (
            patch("amplifier_app_cli.commands.provider.console", test_console),
            patch("amplifier_app_cli.commands.provider.Prompt") as MockPrompt,
        ):
            MockPrompt.ask.return_value = "d"
            result = provider_manage_loop(settings, scope="project")

        assert result == "project"

    def test_w_action_visible_outside_home(self, tmp_path):
        """[w] action should appear when not running from home directory."""
        from amplifier_app_cli.commands.provider import provider_manage_loop

        settings = _make_settings(tmp_path)

        from io import StringIO

        from rich.console import Console

        output = StringIO()
        test_console = Console(file=output, force_terminal=False)

        with (
            patch("amplifier_app_cli.commands.provider.console", test_console),
            patch("amplifier_app_cli.commands.provider.Prompt") as MockPrompt,
            patch(
                "amplifier_app_cli.commands.provider.is_scope_change_available",
                return_value=True,
            ),
        ):
            MockPrompt.ask.return_value = "d"
            provider_manage_loop(settings)

        rendered = output.getvalue()
        assert "Change write scope" in rendered

    def test_w_action_hidden_at_home(self, tmp_path):
        """[w] action should be hidden when running from home directory."""
        from amplifier_app_cli.commands.provider import provider_manage_loop

        settings = _make_settings(tmp_path)

        from io import StringIO

        from rich.console import Console

        output = StringIO()
        test_console = Console(file=output, force_terminal=False)

        with (
            patch("amplifier_app_cli.commands.provider.console", test_console),
            patch("amplifier_app_cli.commands.provider.Prompt") as MockPrompt,
            patch(
                "amplifier_app_cli.commands.provider.is_scope_change_available",
                return_value=False,
            ),
        ):
            MockPrompt.ask.return_value = "d"
            provider_manage_loop(settings)

        rendered = output.getvalue()
        assert "Change write scope" not in rendered

    def test_reorder_writes_to_scope(self, tmp_path):
        """Reorder should write to the current scope, not hardcoded global."""
        from amplifier_app_cli.commands.provider import _manage_reorder_providers

        settings = _make_settings(tmp_path)
        # Seed providers into project scope
        _seed_provider(
            settings,
            "provider-anthropic",
            {"default_model": "claude-sonnet-4-6"},
            priority=1,
        )
        _seed_provider(
            settings,
            "provider-openai",
            {"default_model": "gpt-4o"},
            priority=2,
        )

        providers = settings.get_provider_overrides()

        from io import StringIO

        from rich.console import Console

        output = StringIO()
        test_console = Console(file=output, force_terminal=False)

        with (
            patch("amplifier_app_cli.commands.provider.console", test_console),
            patch("amplifier_app_cli.commands.provider.Prompt") as MockPrompt,
        ):
            MockPrompt.ask.return_value = "2 1"
            _manage_reorder_providers(settings, providers, scope="project")

        # Verify written to project scope
        project_settings = settings._read_scope("project")
        project_providers = project_settings.get("config", {}).get("providers", [])
        assert len(project_providers) == 2

    def test_add_provider_shows_global_info(self, tmp_path):
        """_manage_add_provider should show info that credentials are saved to global."""
        from amplifier_app_cli.commands.provider import _manage_add_provider

        settings = _make_settings(tmp_path)

        from io import StringIO

        from rich.console import Console

        output = StringIO()
        test_console = Console(file=output, force_terminal=False)

        with (
            patch("amplifier_app_cli.commands.provider.console", test_console),
            patch("amplifier_app_cli.commands.provider._ensure_providers_ready"),
            patch("amplifier_app_cli.commands.provider.ProviderManager") as MockPM,
            patch("amplifier_app_cli.commands.provider.Prompt") as MockPrompt,
            patch("amplifier_app_cli.commands.provider.KeyManager"),
            patch(
                "amplifier_app_cli.commands.provider.configure_provider",
                return_value={"default_model": "test-model"},
            ),
        ):
            MockPM.return_value.list_providers.return_value = [
                ("provider-test", "Test Provider", "A test provider")
            ]
            MockPrompt.ask.return_value = "1"
            _manage_add_provider(settings)

        rendered = output.getvalue()
        assert "global" in rendered.lower()

    def test_cli_scope_option_accepted(self, tmp_path):
        """CLI command `provider manage --scope=project` should be accepted."""
        from amplifier_app_cli.commands.provider import provider

        settings = _make_settings(tmp_path)
        runner = CliRunner()
        with (
            patch(
                "amplifier_app_cli.commands.provider._get_settings",
                return_value=settings,
            ),
            patch("amplifier_app_cli.commands.provider._ensure_providers_ready"),
            patch(
                "amplifier_app_cli.commands.provider.validate_scope_cli",
            ),
        ):
            result = runner.invoke(provider, ["manage", "--scope=project"], input="d\n")

        assert result.exit_code == 0, f"Output: {result.output}"

    def test_provider_manage_shows_source_column(self, tmp_path):
        """Manage table should show a Source column with scope annotation."""
        from io import StringIO

        from rich.console import Console

        from amplifier_app_cli.commands.provider import provider_manage_loop

        settings = _make_settings(tmp_path)
        _seed_provider(
            settings,
            "provider-anthropic",
            {"default_model": "claude-sonnet-4-6"},
            priority=1,
        )

        output = StringIO()
        test_console = Console(file=output, force_terminal=False)

        with patch("amplifier_app_cli.commands.provider.console", test_console):
            with patch("amplifier_app_cli.commands.provider.Prompt") as MockPrompt:
                MockPrompt.ask.return_value = "d"
                provider_manage_loop(settings)

        rendered = output.getvalue()
        assert "Source" in rendered
        assert "global" in rendered

    def test_provider_manage_shows_correct_source_for_local_override(self, tmp_path):
        """Source column should show 'local' for a provider overridden in local scope."""
        from io import StringIO

        from rich.console import Console

        from amplifier_app_cli.commands.provider import provider_manage_loop

        settings = _make_settings(tmp_path)
        # Seed provider in global scope
        _seed_provider(
            settings,
            "provider-anthropic",
            {"default_model": "claude-sonnet-4-6"},
            priority=1,
        )
        # Select it in local scope (priority-only selection per folder trust policy)
        local_settings = settings._read_scope("local")
        local_settings.setdefault("config", {})["providers"] = [
            {
                "module": "provider-anthropic",
                "config": {"priority": 0},
            }
        ]
        settings._write_scope("local", local_settings)

        output = StringIO()
        test_console = Console(file=output, force_terminal=False)

        with patch("amplifier_app_cli.commands.provider.console", test_console):
            with patch("amplifier_app_cli.commands.provider.Prompt") as MockPrompt:
                MockPrompt.ask.return_value = "d"
                provider_manage_loop(settings)

        rendered = output.getvalue()
        assert "Source" in rendered
        assert "local" in rendered


# ============================================================
# Task 2: routing manage
# ============================================================


class TestRoutingManage:
    """Tests for `amplifier routing manage` command."""

    def test_routing_manage_command_exists(self):
        """manage should be registered on the routing group."""
        from amplifier_app_cli.commands.routing import routing_group

        command_names = [c.name for c in routing_group.commands.values()]
        assert "manage" in command_names

    def test_routing_manage_loop_displays_active_matrix(self, tmp_path):
        """Routing manage loop should show the active routing matrix name."""
        from amplifier_app_cli.commands.routing import routing_manage_loop

        settings = _make_settings(tmp_path)
        cache_dir = _make_matrix_dir(tmp_path)

        from io import StringIO

        from rich.console import Console

        output = StringIO()
        test_console = Console(file=output, force_terminal=False)

        with (
            patch("amplifier_app_cli.commands.routing.console", test_console),
            patch("amplifier_app_cli.commands.routing.Prompt") as MockPrompt,
            patch(
                "amplifier_app_cli.commands.routing._discover_matrix_files",
                return_value=list(cache_dir.rglob("*.yaml")),
            ),
        ):
            MockPrompt.ask.return_value = "d"
            routing_manage_loop(settings)

        rendered = output.getvalue()
        assert "balanced" in rendered.lower()

    # --------------------------------------------------------
    # Scope integration tests (task-3-routing-manage-scope)
    # --------------------------------------------------------

    def test_routing_manage_loop_shows_scope_indicator(self, tmp_path):
        """Scope indicator should appear in routing manage loop output."""
        from amplifier_app_cli.commands.routing import routing_manage_loop

        settings = _make_settings(tmp_path)
        cache_dir = _make_matrix_dir(tmp_path)

        from io import StringIO

        from rich.console import Console

        output = StringIO()
        test_console = Console(file=output, force_terminal=False)

        with (
            patch("amplifier_app_cli.commands.routing.console", test_console),
            patch("amplifier_app_cli.commands.routing.Prompt") as MockPrompt,
            patch(
                "amplifier_app_cli.commands.routing._discover_matrix_files",
                return_value=list(cache_dir.rglob("*.yaml")),
            ),
        ):
            MockPrompt.ask.return_value = "d"
            routing_manage_loop(settings)

        rendered = output.getvalue()
        assert "Saving to" in rendered

    def test_routing_manage_loop_returns_scope(self, tmp_path):
        """routing_manage_loop should return the current scope when done."""
        from amplifier_app_cli.commands.routing import routing_manage_loop

        settings = _make_settings(tmp_path)
        cache_dir = _make_matrix_dir(tmp_path)

        from io import StringIO

        from rich.console import Console

        output = StringIO()
        test_console = Console(file=output, force_terminal=False)

        with (
            patch("amplifier_app_cli.commands.routing.console", test_console),
            patch("amplifier_app_cli.commands.routing.Prompt") as MockPrompt,
            patch(
                "amplifier_app_cli.commands.routing._discover_matrix_files",
                return_value=list(cache_dir.rglob("*.yaml")),
            ),
        ):
            MockPrompt.ask.return_value = "d"
            result = routing_manage_loop(settings, scope="project")

        assert result == "project"

    def test_routing_manage_select_writes_to_scope(self, tmp_path):
        """Selecting a matrix in the manage loop should write to current scope."""
        from amplifier_app_cli.commands.routing import routing_manage_loop

        settings = _make_settings(tmp_path)
        cache_dir = _make_matrix_dir(tmp_path)

        from io import StringIO

        from rich.console import Console

        output = StringIO()
        test_console = Console(file=output, force_terminal=False)

        # Simulate: select matrix "s1" (balanced is #1), then done
        responses = iter(["s1", "d"])
        with (
            patch("amplifier_app_cli.commands.routing.console", test_console),
            patch("amplifier_app_cli.commands.routing.Prompt") as MockPrompt,
            patch(
                "amplifier_app_cli.commands.routing._discover_matrix_files",
                return_value=list(cache_dir.rglob("*.yaml")),
            ),
        ):
            MockPrompt.ask.side_effect = lambda *args, **kwargs: next(responses)
            routing_manage_loop(settings, scope="project")

        # Verify write went to project scope
        project_settings = settings._read_scope("project")
        assert project_settings.get("routing", {}).get("matrix") == "balanced"

    def test_routing_manage_cli_accepts_scope(self, tmp_path):
        """CLI command `routing manage --scope project` should be accepted."""
        from amplifier_app_cli.commands.routing import routing_group

        settings = _make_settings(tmp_path)
        cache_dir = _make_matrix_dir(tmp_path)
        runner = CliRunner()
        with (
            patch(
                "amplifier_app_cli.commands.routing._get_settings",
                return_value=settings,
            ),
            patch(
                "amplifier_app_cli.commands.routing._discover_matrix_files",
                return_value=list(cache_dir.rglob("*.yaml")),
            ),
            patch(
                "amplifier_app_cli.commands.routing.validate_scope_cli",
            ),
        ):
            result = runner.invoke(
                routing_group, ["manage", "--scope", "project"], input="d\n"
            )

        assert result.exit_code == 0, f"Output: {result.output}"


# ============================================================
# Task 3: init dashboard
# ============================================================


class TestInitDashboard:
    """Tests for `amplifier init` combined dashboard."""

    def test_init_command_exists(self):
        """init_cmd should be importable and be a Click command."""
        from amplifier_app_cli.commands.init import init_cmd

        assert init_cmd is not None
        import click

        assert isinstance(init_cmd, click.Command)

    def test_init_cmd_exported(self):
        """init_cmd should be in commands/__init__.py exports."""
        from amplifier_app_cli.commands import __all__ as cmd_exports

        assert "init_cmd" in cmd_exports

    def test_init_dashboard_shows_combined_view(self, tmp_path):
        """Dashboard should show both provider summary and routing info."""
        from amplifier_app_cli.commands.init import init_dashboard_loop

        settings = _make_settings(tmp_path)
        _seed_provider(
            settings,
            "provider-anthropic",
            {"default_model": "claude-sonnet-4-6"},
            priority=1,
        )
        cache_dir = _make_matrix_dir(tmp_path)

        from io import StringIO

        from rich.console import Console

        output = StringIO()
        test_console = Console(file=output, force_terminal=False)

        with (
            patch("amplifier_app_cli.commands.init.console", test_console),
            patch("amplifier_app_cli.commands.init.Prompt") as MockPrompt,
            patch(
                "amplifier_app_cli.commands.init._discover_matrix_files",
                return_value=list(cache_dir.rglob("*.yaml")),
            ),
        ):
            MockPrompt.ask.return_value = "d"
            init_dashboard_loop(settings)

        rendered = output.getvalue()
        # Should show header
        assert "Amplifier Setup" in rendered
        # Should show provider info
        assert "anthropic" in rendered.lower()
        # Should show routing info
        assert "balanced" in rendered.lower()

    def test_init_dashboard_shows_scope_indicator(self, tmp_path):
        """Scope indicator should appear unconditionally in init dashboard."""
        from amplifier_app_cli.commands.init import init_dashboard_loop

        settings = _make_settings(tmp_path)
        # No providers seeded — indicator must still appear
        cache_dir = _make_matrix_dir(tmp_path)

        from io import StringIO

        from rich.console import Console

        output = StringIO()
        test_console = Console(file=output, force_terminal=False)

        with (
            patch("amplifier_app_cli.commands.init.console", test_console),
            patch("amplifier_app_cli.commands.init.Prompt") as MockPrompt,
            patch(
                "amplifier_app_cli.commands.init._discover_matrix_files",
                return_value=list(cache_dir.rglob("*.yaml")),
            ),
        ):
            MockPrompt.ask.return_value = "d"
            init_dashboard_loop(settings)

        rendered = output.getvalue()
        assert "Saving to" in rendered

    def test_init_dashboard_passes_scope_to_provider_manage(self, tmp_path):
        """init_dashboard_loop should pass scope= to provider_manage_loop."""
        from amplifier_app_cli.commands.init import init_dashboard_loop

        settings = _make_settings(tmp_path)
        _seed_provider(
            settings,
            "provider-anthropic",
            {"default_model": "claude-sonnet-4-6"},
            priority=1,
        )
        cache_dir = _make_matrix_dir(tmp_path)

        from io import StringIO
        from unittest.mock import MagicMock

        from rich.console import Console

        output = StringIO()
        test_console = Console(file=output, force_terminal=False)

        # Simulate: user picks "p" (provider), then "d" (done)
        responses = iter(["p", "d"])
        mock_provider_loop = MagicMock(return_value="global")

        with (
            patch("amplifier_app_cli.commands.init.console", test_console),
            patch("amplifier_app_cli.commands.init.Prompt") as MockPrompt,
            patch(
                "amplifier_app_cli.commands.init._discover_matrix_files",
                return_value=list(cache_dir.rglob("*.yaml")),
            ),
            patch(
                "amplifier_app_cli.commands.provider.provider_manage_loop",
                mock_provider_loop,
            ),
        ):
            MockPrompt.ask.side_effect = lambda *args, **kwargs: next(responses)
            init_dashboard_loop(settings)

        # Verify provider_manage_loop was called with scope= keyword
        assert mock_provider_loop.called, "provider_manage_loop was never called"
        call_kwargs = mock_provider_loop.call_args.kwargs
        assert "scope" in call_kwargs, (
            f"provider_manage_loop was not called with scope= kwarg; "
            f"got kwargs={call_kwargs}"
        )

    def test_init_dashboard_shows_source_column(self, tmp_path):
        """Provider table in init dashboard should show a Source column with scope annotation."""
        from amplifier_app_cli.commands.init import init_dashboard_loop

        settings = _make_settings(tmp_path)
        _seed_provider(
            settings,
            "provider-anthropic",
            {"default_model": "claude-sonnet-4-6"},
            priority=1,
        )
        cache_dir = _make_matrix_dir(tmp_path)

        from io import StringIO

        from rich.console import Console

        output = StringIO()
        test_console = Console(file=output, force_terminal=False)

        with (
            patch("amplifier_app_cli.commands.init.console", test_console),
            patch("amplifier_app_cli.commands.init.Prompt") as MockPrompt,
            patch(
                "amplifier_app_cli.commands.init._discover_matrix_files",
                return_value=list(cache_dir.rglob("*.yaml")),
            ),
        ):
            MockPrompt.ask.return_value = "d"
            init_dashboard_loop(settings)

        rendered = output.getvalue()
        # Should show Source column header
        assert "Source" in rendered, (
            f"'Source' column missing from init dashboard output:\n{rendered}"
        )
        # Should show the scope annotation for the seeded provider
        assert "global" in rendered, (
            f"'global' scope annotation missing from init dashboard output:\n{rendered}"
        )


# ============================================================
# Task 4: First-run updates
# ============================================================


class TestFirstRunUpdates:
    """Tests for updated first-run detection."""

    def test_prompt_first_run_references_init(self):
        """First-run prompt should reference `amplifier init`."""
        import inspect

        from amplifier_app_cli.commands.init import prompt_first_run_init

        source = inspect.getsource(prompt_first_run_init)
        assert "amplifier init" in source

    def test_init_command_removed_test_is_gone(self):
        """The old test_init_command_removed assertion should no longer hold.

        init_cmd IS now exported, so the old assertion would fail.
        This test validates the new state.
        """
        from amplifier_app_cli.commands import __all__ as cmd_exports

        # init_cmd should NOW be in exports (opposite of old test)
        assert "init_cmd" in cmd_exports


# ============================================================
# Bug fixes: ensure providers installed + graceful error handling
# ============================================================


class TestEnsureProvidersReadyOnEntry:
    """init_cmd and routing_manage must call _ensure_providers_ready before entering loops."""

    def test_init_cmd_ensures_providers_ready(self, tmp_path):
        """init_cmd should call _ensure_providers_ready before entering the dashboard."""
        from amplifier_app_cli.commands.init import init_cmd

        settings = _make_settings(tmp_path)
        # Seed a provider so init_cmd skips the "no providers" branch and goes straight to
        # init_dashboard_loop, which allows us to quit with "d".
        _seed_provider(
            settings,
            "provider-anthropic",
            {"default_model": "claude-sonnet-4-6"},
            priority=1,
        )
        runner = CliRunner()
        with (
            patch(
                "amplifier_app_cli.commands.init._get_settings",
                return_value=settings,
            ),
            patch(
                "amplifier_app_cli.commands.provider._ensure_providers_ready"
            ) as mock_ensure,
            patch("amplifier_app_cli.commands.init.Prompt") as MockPrompt,
            patch(
                "amplifier_app_cli.commands.init._discover_matrix_files",
                return_value=[],
            ),
        ):
            MockPrompt.ask.return_value = "d"
            result = runner.invoke(init_cmd)

        assert result.exit_code == 0, f"Output: {result.output}"
        mock_ensure.assert_called_once()

    def test_routing_manage_cmd_ensures_providers_ready(self, tmp_path):
        """routing_manage should call _ensure_providers_ready before entering the loop."""
        from amplifier_app_cli.commands.routing import routing_group

        settings = _make_settings(tmp_path)
        cache_dir = _make_matrix_dir(tmp_path)
        runner = CliRunner()
        with (
            patch(
                "amplifier_app_cli.commands.routing._get_settings",
                return_value=settings,
            ),
            patch(
                "amplifier_app_cli.commands.provider._ensure_providers_ready"
            ) as mock_ensure,
            patch(
                "amplifier_app_cli.commands.routing._discover_matrix_files",
                return_value=list(cache_dir.rglob("*.yaml")),
            ),
            patch(
                "amplifier_app_cli.commands.routing.validate_scope_cli",
            ),
        ):
            result = runner.invoke(routing_group, ["manage"], input="d\n")

        assert result.exit_code == 0, f"Output: {result.output}"
        mock_ensure.assert_called_once()


class TestEditProviderErrorHandling:
    """_manage_edit_provider must catch configure_provider errors and return to the loop."""

    def test_manage_edit_provider_catches_config_error(self, tmp_path):
        """Edit provider should catch config errors and return to manage loop, not crash."""
        from io import StringIO

        from rich.console import Console

        from amplifier_app_cli.commands.provider import provider_manage_loop

        settings = _make_settings(tmp_path)
        _seed_provider(
            settings,
            "provider-anthropic",
            {"default_model": "claude-sonnet"},
            priority=1,
        )

        output = StringIO()
        test_console = Console(file=output, force_terminal=False)

        with (
            patch("amplifier_app_cli.commands.provider.console", test_console),
            patch("amplifier_app_cli.commands.provider.Prompt") as MockPrompt,
            patch(
                "amplifier_app_cli.commands.provider.configure_provider",
                side_effect=ValueError("base_url or client must be provided"),
            ),
            patch("amplifier_app_cli.commands.provider.KeyManager"),
        ):
            # e1 -> edit provider 1 (triggers error), d -> done (exits gracefully)
            MockPrompt.ask.side_effect = ["e1", "d"]
            result = provider_manage_loop(settings)

        # Should return normally (not crash)
        assert result == "global"
        rendered = output.getvalue()
        assert "failed" in rendered.lower() or "error" in rendered.lower(), (
            f"Expected error message in output, got:\n{rendered}"
        )
