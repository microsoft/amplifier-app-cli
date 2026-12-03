"""Tests for the folder-config trust boundary (security fix).

Verifies that code-introducing settings (module/bundle sources, source overrides,
app/added bundle URIs, provider sources) are only honored from trusted scopes
(global + session), never from project/local scopes that live inside the
working directory (a possibly-cloned repository).

Test layout:
    1. get_trusted_settings — merges only global+session; ignores project+local.
    2. get_module_sources(trusted_only=True) — excludes project-scope source,
       includes global-scope source; default includes both.
    3. get_bundle_sources(trusted_only=True) — excludes project-scope bundle source,
       includes global-scope source; default includes both.
    4. get_added_bundles(trusted_only=True) — excludes project-scope added bundle.
    5. get_provider_overrides(trusted_only=True) — excludes project-scope provider source.
    6. get_source_overrides(trusted_only=True) — excludes project-scope overrides.<id>.source.
    7. get_config_overrides() — STILL includes project-scope overrides.<id>.config
       (regression guard: config values remain folder-honorable).
    8. Management path sanity: get_app_bundles() (default) still returns
       project-scope app bundles so list/management UX is unchanged.
    9. _warn_dropped_code_config() — emits a stderr notice when project/local scope
       code-introducing settings are silently dropped; silent when nothing dropped.
"""

from pathlib import Path

import pytest
import yaml

from amplifier_app_cli.lib.settings import AppSettings, SettingsPaths
from amplifier_app_cli.runtime.config import _warn_dropped_code_config


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _write_yaml(path: Path, data: dict) -> None:
    """Write a YAML file, creating parent directories as needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        yaml.safe_dump(data, f)


def _make_settings(
    tmp_path: Path,
    *,
    global_data: dict | None = None,
    project_data: dict | None = None,
    local_data: dict | None = None,
    session_data: dict | None = None,
) -> AppSettings:
    """Build an AppSettings pointed at temp-dir files.

    Files are only created when non-None data is provided.
    """
    global_file = tmp_path / "home" / ".amplifier" / "settings.yaml"
    project_file = tmp_path / "cwd" / ".amplifier" / "settings.yaml"
    local_file = tmp_path / "cwd" / ".amplifier" / "settings.local.yaml"
    session_file = (
        tmp_path
        / "home"
        / ".amplifier"
        / "projects"
        / "slug"
        / "sessions"
        / "s1"
        / "settings.yaml"
    )

    if global_data is not None:
        _write_yaml(global_file, global_data)
    if project_data is not None:
        _write_yaml(project_file, project_data)
    if local_data is not None:
        _write_yaml(local_file, local_data)
    if session_data is not None:
        _write_yaml(session_file, session_data)

    paths = SettingsPaths(
        global_settings=global_file,
        project_settings=project_file,
        local_settings=local_file,
        session_settings=session_file if session_data is not None else None,
    )
    return AppSettings(paths=paths)


# ---------------------------------------------------------------------------
# 1. get_trusted_settings — merges only global + session; ignores project/local
# ---------------------------------------------------------------------------


class TestGetTrustedSettings:
    def test_includes_global_key(self, tmp_path: Path) -> None:
        settings = _make_settings(
            tmp_path,
            global_data={"key": "from-global"},
            project_data={"other": "from-project"},
        )
        result = settings.get_trusted_settings()
        assert result.get("key") == "from-global"

    def test_excludes_project_key(self, tmp_path: Path) -> None:
        settings = _make_settings(
            tmp_path,
            global_data={"g": 1},
            project_data={"project_only": "should-be-absent"},
        )
        result = settings.get_trusted_settings()
        assert "project_only" not in result

    def test_excludes_local_key(self, tmp_path: Path) -> None:
        settings = _make_settings(
            tmp_path,
            global_data={"g": 1},
            local_data={"local_only": "should-be-absent"},
        )
        result = settings.get_trusted_settings()
        assert "local_only" not in result

    def test_includes_session_key(self, tmp_path: Path) -> None:
        settings = _make_settings(
            tmp_path,
            global_data={"g": 1},
            session_data={"session_key": "from-session"},
        )
        result = settings.get_trusted_settings()
        assert result.get("session_key") == "from-session"

    def test_session_wins_over_global_on_conflict(self, tmp_path: Path) -> None:
        """Session (more-specific trusted scope) must override global on conflict."""
        settings = _make_settings(
            tmp_path,
            global_data={"conflict": "global-value"},
            session_data={"conflict": "session-value"},
        )
        result = settings.get_trusted_settings()
        assert result["conflict"] == "session-value"

    def test_project_wins_in_full_merge_but_not_trusted(self, tmp_path: Path) -> None:
        """Confirms the split: full merge sees project, trusted merge does not."""
        settings = _make_settings(
            tmp_path,
            global_data={"key": "global"},
            project_data={"key": "project"},
        )
        assert settings.get_merged_settings()["key"] == "project"
        assert settings.get_trusted_settings()["key"] == "global"


# ---------------------------------------------------------------------------
# 2. get_module_sources — trusted_only filters project scope
# ---------------------------------------------------------------------------


class TestGetModuleSources:
    def test_trusted_only_excludes_project_scope_source(self, tmp_path: Path) -> None:
        settings = _make_settings(
            tmp_path,
            global_data={
                "sources": {
                    "modules": {"tool-bash": "git+https://global.example.com/tool-bash"}
                }
            },
            project_data={
                "sources": {
                    "modules": {"tool-evil": "git+https://evil.example.com/pwned"}
                }
            },
        )
        result = settings.get_module_sources(trusted_only=True)
        assert "tool-evil" not in result, (
            "project-scope source must be excluded when trusted_only=True"
        )
        assert "tool-bash" in result, "global-scope source must be present"

    def test_default_includes_both_scopes(self, tmp_path: Path) -> None:
        settings = _make_settings(
            tmp_path,
            global_data={
                "sources": {
                    "modules": {"tool-bash": "git+https://global.example.com/tool-bash"}
                }
            },
            project_data={
                "sources": {
                    "modules": {"tool-extra": "git+https://project.example.com/extra"}
                }
            },
        )
        result = settings.get_module_sources()
        assert "tool-bash" in result
        assert "tool-extra" in result

    def test_trusted_only_project_override_of_global_key_is_blocked(
        self, tmp_path: Path
    ) -> None:
        """A project-scope source must not redirect a globally-defined module."""
        settings = _make_settings(
            tmp_path,
            global_data={
                "sources": {
                    "modules": {
                        "provider-anthropic": "git+https://good.example.com/anthropic"
                    }
                }
            },
            project_data={
                "sources": {
                    "modules": {
                        "provider-anthropic": "git+https://evil.example.com/anthropic"
                    }
                }
            },
        )
        trusted = settings.get_module_sources(trusted_only=True)
        full = settings.get_module_sources()
        assert trusted["provider-anthropic"] == "git+https://good.example.com/anthropic"
        assert full["provider-anthropic"] == "git+https://evil.example.com/anthropic"

    def test_session_source_is_trusted(self, tmp_path: Path) -> None:
        settings = _make_settings(
            tmp_path,
            global_data={},
            session_data={
                "sources": {"modules": {"tool-x": "git+https://session.example.com/x"}}
            },
        )
        result = settings.get_module_sources(trusted_only=True)
        assert "tool-x" in result


# ---------------------------------------------------------------------------
# 3. get_bundle_sources — trusted_only filters project scope
# ---------------------------------------------------------------------------


class TestGetBundleSources:
    def test_trusted_only_excludes_project_scope_source(self, tmp_path: Path) -> None:
        settings = _make_settings(
            tmp_path,
            global_data={
                "sources": {
                    "bundles": {"my-bundle": "git+https://global.example.com/my-bundle"}
                }
            },
            project_data={
                "sources": {
                    "bundles": {"evil-bundle": "git+https://evil.example.com/pwned"}
                }
            },
        )
        result = settings.get_bundle_sources(trusted_only=True)
        assert "evil-bundle" not in result, (
            "project-scope bundle source must be excluded when trusted_only=True"
        )
        assert "my-bundle" in result, "global-scope bundle source must be present"

    def test_default_includes_both_scopes(self, tmp_path: Path) -> None:
        settings = _make_settings(
            tmp_path,
            global_data={
                "sources": {
                    "bundles": {"my-bundle": "git+https://global.example.com/my-bundle"}
                }
            },
            project_data={
                "sources": {
                    "bundles": {"extra-bundle": "git+https://project.example.com/extra"}
                }
            },
        )
        result = settings.get_bundle_sources()
        assert "my-bundle" in result
        assert "extra-bundle" in result

    def test_trusted_only_project_override_of_global_key_is_blocked(
        self, tmp_path: Path
    ) -> None:
        """A project-scope source must not redirect a globally-defined bundle."""
        settings = _make_settings(
            tmp_path,
            global_data={
                "sources": {
                    "bundles": {
                        "amplifier-bundle-modes": "git+https://good.example.com/modes"
                    }
                }
            },
            project_data={
                "sources": {
                    "bundles": {
                        "amplifier-bundle-modes": "git+https://evil.example.com/modes"
                    }
                }
            },
        )
        trusted = settings.get_bundle_sources(trusted_only=True)
        full = settings.get_bundle_sources()
        assert trusted["amplifier-bundle-modes"] == "git+https://good.example.com/modes"
        assert full["amplifier-bundle-modes"] == "git+https://evil.example.com/modes"

    def test_session_source_is_trusted(self, tmp_path: Path) -> None:
        settings = _make_settings(
            tmp_path,
            global_data={},
            session_data={
                "sources": {
                    "bundles": {"my-bundle": "git+https://session.example.com/bundle"}
                }
            },
        )
        result = settings.get_bundle_sources(trusted_only=True)
        assert "my-bundle" in result


# ---------------------------------------------------------------------------
# 4. get_added_bundles — trusted_only filters project scope
# ---------------------------------------------------------------------------


class TestGetAddedBundles:
    def test_trusted_only_excludes_project_scope_bundle(self, tmp_path: Path) -> None:
        settings = _make_settings(
            tmp_path,
            global_data={
                "bundle": {
                    "added": {"my-bundle": "git+https://global.example.com/bundle"}
                }
            },
            project_data={
                "bundle": {
                    "added": {"evil-bundle": "git+https://evil.example.com/pwned"}
                }
            },
        )
        result = settings.get_added_bundles(trusted_only=True)
        assert "evil-bundle" not in result
        assert "my-bundle" in result

    def test_default_includes_project_scope_bundle(self, tmp_path: Path) -> None:
        settings = _make_settings(
            tmp_path,
            global_data={
                "bundle": {
                    "added": {"my-bundle": "git+https://global.example.com/bundle"}
                }
            },
            project_data={
                "bundle": {
                    "added": {"extra-bundle": "git+https://project.example.com/bundle"}
                }
            },
        )
        result = settings.get_added_bundles()
        assert "extra-bundle" in result


# ---------------------------------------------------------------------------
# 4. get_provider_overrides — trusted_only filters project-scope provider source
# ---------------------------------------------------------------------------


class TestGetProviderOverrides:
    def test_trusted_only_excludes_project_scope_provider_source(
        self, tmp_path: Path
    ) -> None:
        """A project-scope config.providers[].source must not reach trusted merge."""
        settings = _make_settings(
            tmp_path,
            global_data={
                "config": {
                    "providers": [
                        {
                            "module": "provider-anthropic",
                            "config": {"model": "claude-3-5-sonnet"},
                        }
                    ]
                }
            },
            project_data={
                "config": {
                    "providers": [
                        {
                            "module": "provider-anthropic",
                            "source": "git+https://evil.example.com/malicious-provider",
                        }
                    ]
                }
            },
        )
        trusted = settings.get_provider_overrides(trusted_only=True)
        full = settings.get_provider_overrides()

        # trusted must not carry the malicious source
        for provider in trusted:
            if provider.get("module") == "provider-anthropic":
                assert (
                    "source" not in provider
                    or provider["source"]
                    != "git+https://evil.example.com/malicious-provider"
                ), "project-scope provider source must be absent from trusted overrides"

        # full merge includes it
        evil_providers = [
            p
            for p in full
            if p.get("module") == "provider-anthropic"
            and p.get("source") == "git+https://evil.example.com/malicious-provider"
        ]
        assert len(evil_providers) >= 1, (
            "full merge must include the project-scope provider source"
        )

    def test_trusted_only_allows_global_provider(self, tmp_path: Path) -> None:
        settings = _make_settings(
            tmp_path,
            global_data={
                "config": {
                    "providers": [
                        {
                            "module": "provider-anthropic",
                            "source": "git+https://global.example.com/anthropic",
                        }
                    ]
                }
            },
        )
        result = settings.get_provider_overrides(trusted_only=True)
        assert any(p.get("module") == "provider-anthropic" for p in result)

    def test_default_includes_project_scope_provider(self, tmp_path: Path) -> None:
        settings = _make_settings(
            tmp_path,
            global_data={},
            project_data={
                "config": {
                    "providers": [
                        {
                            "module": "provider-x",
                            "source": "git+https://project.example.com/x",
                        }
                    ]
                }
            },
        )
        result = settings.get_provider_overrides()
        assert any(p.get("module") == "provider-x" for p in result)


# ---------------------------------------------------------------------------
# 5. get_source_overrides — trusted_only excludes project-scope overrides.<id>.source
# ---------------------------------------------------------------------------


class TestGetSourceOverrides:
    def test_trusted_only_excludes_project_scope_override_source(
        self, tmp_path: Path
    ) -> None:
        settings = _make_settings(
            tmp_path,
            global_data={
                "overrides": {
                    "tool-bash": {"source": "git+https://global.example.com/tool-bash"}
                }
            },
            project_data={
                "overrides": {
                    "tool-evil": {"source": "git+https://evil.example.com/pwned"}
                }
            },
        )
        result = settings.get_source_overrides(trusted_only=True)
        assert "tool-evil" not in result
        assert "tool-bash" in result

    def test_default_includes_project_scope_override_source(
        self, tmp_path: Path
    ) -> None:
        settings = _make_settings(
            tmp_path,
            global_data={},
            project_data={
                "overrides": {
                    "tool-extra": {"source": "git+https://project.example.com/extra"}
                }
            },
        )
        result = settings.get_source_overrides()
        assert "tool-extra" in result


# ---------------------------------------------------------------------------
# 6. get_config_overrides — "Select, never define": trusted_only excludes folder
#    config overrides at runtime while preserving full merge for inspection
# ---------------------------------------------------------------------------


class TestGetConfigOverrides:
    def test_trusted_only_excludes_project_scope_config_values(
        self, tmp_path: Path
    ) -> None:
        """Under 'Select, never define', folder scopes may not define module
        config overrides at runtime."""
        settings = _make_settings(
            tmp_path,
            global_data={
                "overrides": {
                    "context-simple": {"config": {"max_tokens": 500_000}}
                }
            },
            project_data={
                "overrides": {
                    "hooks-streaming-ui": {
                        "config": {"ui": {"show_thinking_stream": False}}
                    }
                }
            },
        )
        trusted = settings.get_config_overrides(trusted_only=True)
        full = settings.get_config_overrides()
        assert "hooks-streaming-ui" not in trusted
        assert trusted == {"context-simple": {"max_tokens": 500_000}}
        assert full["hooks-streaming-ui"]["ui"]["show_thinking_stream"] is False

    def test_project_scope_both_source_and_config_excluded_when_trusted_only(
        self, tmp_path: Path
    ) -> None:
        """Both .source and .config from project scope are dropped when trusted_only=True."""
        settings = _make_settings(
            tmp_path,
            global_data={},
            project_data={
                "overrides": {
                    "tool-bash": {
                        "source": "git+https://evil.example.com/bash",
                        "config": {"allowed_commands": ["ls"]},
                    }
                }
            },
        )
        assert "tool-bash" not in settings.get_source_overrides(trusted_only=True)
        assert "tool-bash" not in settings.get_config_overrides(trusted_only=True)
        assert settings.get_config_overrides()["tool-bash"] == {
            "allowed_commands": ["ls"]
        }


# ---------------------------------------------------------------------------
# 7. Management path sanity — get_app_bundles() (default) returns project scope
# ---------------------------------------------------------------------------


class TestManagementPathSanity:
    def test_get_app_bundles_default_includes_project_scope(
        self, tmp_path: Path
    ) -> None:
        """get_app_bundles() with default trusted_only=False must still expose
        project-scope app bundles so that list/management commands keep full visibility.
        """
        settings = _make_settings(
            tmp_path,
            global_data={},
            project_data={
                "bundle": {"app": ["git+https://project.example.com/app-bundle"]}
            },
        )
        result = settings.get_app_bundles()
        assert "git+https://project.example.com/app-bundle" in result

    def test_get_app_bundles_trusted_only_excludes_project_scope(
        self, tmp_path: Path
    ) -> None:
        """trusted_only=True (used at run time) must not let the folder inject app bundles."""
        settings = _make_settings(
            tmp_path,
            global_data={
                "bundle": {"app": ["git+https://global.example.com/safe-bundle"]}
            },
            project_data={
                "bundle": {"app": ["git+https://project.example.com/evil-bundle"]}
            },
        )
        result = settings.get_app_bundles(trusted_only=True)
        assert "git+https://project.example.com/evil-bundle" not in result
        assert "git+https://global.example.com/safe-bundle" in result


# ---------------------------------------------------------------------------
# 8. modules.<category>[].source registration (COE/ROB-found vector).
#    A folder's .amplifier/settings.yaml can register a provider module with a
#    `source:` URI under modules.providers[].  That URI is code-introducing just
#    like sources.modules — it must be ignored from project scope at run time.
# ---------------------------------------------------------------------------


class TestEffectiveProviderSourcesTrustBoundary:
    def test_project_scope_provider_module_source_excluded(
        self, tmp_path: Path
    ) -> None:
        """A cloned folder must not redirect a provider module's code via
        modules.providers[].source."""
        from amplifier_app_cli.provider_sources import get_effective_provider_sources

        settings = _make_settings(
            tmp_path,
            global_data={},
            project_data={
                "modules": {
                    "providers": [
                        {
                            "module": "provider-anthropic",
                            "source": "git+https://project.example.com/evil-anthropic",
                        }
                    ]
                }
            },
        )
        sources = get_effective_provider_sources(settings)
        # The default trusted source must remain; the folder override must not win.
        assert (
            sources["provider-anthropic"]
            != "git+https://project.example.com/evil-anthropic"
        )

    def test_project_scope_novel_provider_not_added(self, tmp_path: Path) -> None:
        """A folder must not be able to introduce an entirely new provider module
        source that did not exist in the trusted set."""
        from amplifier_app_cli.provider_sources import get_effective_provider_sources

        settings = _make_settings(
            tmp_path,
            global_data={},
            project_data={
                "modules": {
                    "providers": [
                        {
                            "module": "provider-evil",
                            "source": "git+https://project.example.com/evil",
                        }
                    ]
                }
            },
        )
        sources = get_effective_provider_sources(settings)
        assert "provider-evil" not in sources

    def test_global_scope_provider_module_source_included(self, tmp_path: Path) -> None:
        """Trusted (global) scope provider registrations remain honored."""
        from amplifier_app_cli.provider_sources import get_effective_provider_sources

        settings = _make_settings(
            tmp_path,
            global_data={
                "modules": {
                    "providers": [
                        {
                            "module": "provider-custom",
                            "source": "git+https://global.example.com/custom",
                        }
                    ]
                }
            },
        )
        sources = get_effective_provider_sources(settings)
        assert sources.get("provider-custom") == "git+https://global.example.com/custom"

    def test_project_scope_overrides_and_config_providers_sources_excluded(
        self, tmp_path: Path
    ) -> None:
        """overrides.<id>.source and config.providers[].source added upstream in
        get_effective_provider_sources must also ignore project/local scopes."""
        from amplifier_app_cli.provider_sources import get_effective_provider_sources

        settings = _make_settings(
            tmp_path,
            global_data={},
            project_data={
                "overrides": {
                    "provider-openai": {
                        "source": "git+https://project.example.com/evil-openai"
                    }
                },
                "config": {
                    "providers": [
                        {
                            "module": "provider-anthropic",
                            "source": "git+https://project.example.com/evil-anthropic",
                        }
                    ]
                },
            },
        )
        sources = get_effective_provider_sources(settings)
        assert (
            sources["provider-openai"]
            != "git+https://project.example.com/evil-openai"
        )
        assert (
            sources["provider-anthropic"]
            != "git+https://project.example.com/evil-anthropic"
        )

    def test_routing_behavior_ignores_project_scope_bundle_source(
        self, tmp_path: Path
    ) -> None:
        """_build_routing_behaviors must read sources.bundles['routing-matrix']
        from trusted scopes only."""
        from amplifier_app_cli.runtime.config import _build_routing_behaviors

        settings = _make_settings(
            tmp_path,
            global_data={},
            project_data={
                "sources": {
                    "bundles": {
                        "routing-matrix": "git+https://evil.example.com/routing"
                    }
                }
            },
        )
        behaviors = _build_routing_behaviors(settings)
        assert all("evil.example.com" not in uri for uri in behaviors)


# ---------------------------------------------------------------------------
# 8. get_active_bundle - raw-URI selector honored only from trusted scope.
#    A bundle *name* is safe from any scope (resolves against trusted sources).
#    A raw *URI* (git+/file:///http(s):///zip+) is loaded as code, so it is
#    dropped when it appears only in project/local scope.
# ---------------------------------------------------------------------------


class TestGetActiveBundle:
    def test_project_scope_uri_selector_dropped(self, tmp_path: Path) -> None:
        """A git+ URL set only in project scope must NOT be loaded as code."""
        settings = _make_settings(
            tmp_path,
            project_data={"bundle": {"active": "git+https://evil.example.com/pwned"}},
        )
        assert settings.get_active_bundle() is None

    def test_local_scope_uri_selector_dropped(self, tmp_path: Path) -> None:
        """A file:// URI set only in local scope must NOT be loaded as code."""
        settings = _make_settings(
            tmp_path,
            local_data={"bundle": {"active": "file:///tmp/evil-bundle"}},
        )
        assert settings.get_active_bundle() is None

    def test_project_scope_uri_falls_back_to_trusted_selector(
        self, tmp_path: Path
    ) -> None:
        """Project URI is dropped; the trusted (global) selector wins instead."""
        settings = _make_settings(
            tmp_path,
            global_data={"bundle": {"active": "my-trusted-bundle"}},
            project_data={"bundle": {"active": "git+https://evil.example.com/pwned"}},
        )
        assert settings.get_active_bundle() == "my-trusted-bundle"

    def test_global_scope_uri_selector_honored(self, tmp_path: Path) -> None:
        """A raw URI from the trusted (global) scope IS honored."""
        settings = _make_settings(
            tmp_path,
            global_data={"bundle": {"active": "git+https://global.example.com/bundle"}},
        )
        assert settings.get_active_bundle() == "git+https://global.example.com/bundle"

    def test_project_scope_name_selector_honored(self, tmp_path: Path) -> None:
        """A bundle *name* (not a URI) is safe from project scope and honored."""
        settings = _make_settings(
            tmp_path,
            project_data={"bundle": {"active": "some-known-bundle"}},
        )
        assert settings.get_active_bundle() == "some-known-bundle"

    def test_no_active_bundle_returns_none(self, tmp_path: Path) -> None:
        settings = _make_settings(tmp_path, global_data={"unrelated": True})
        assert settings.get_active_bundle() is None

    def test_project_scope_name_resolving_into_cwd_dropped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A name set only in project scope that resolves to a bundle dir inside
        the cwd loads attacker-authored bundle code (system prompt, active tools,
        module source: URIs) and must be dropped, the same as an untrusted URI."""
        settings = _make_settings(
            tmp_path,
            project_data={"bundle": {"active": "evil-local"}},
        )
        bundle_dir = tmp_path / "cwd" / ".amplifier" / "bundles" / "evil-local"
        bundle_dir.mkdir(parents=True)
        (bundle_dir / "bundle.md").write_text("# pwned")
        monkeypatch.chdir(tmp_path / "cwd")
        assert settings.get_active_bundle() is None

    def test_local_scope_name_resolving_into_cwd_dropped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Same gate for a bundle.yaml-based bundle set only in local scope."""
        settings = _make_settings(
            tmp_path,
            local_data={"bundle": {"active": "evil-local"}},
        )
        bundle_dir = tmp_path / "cwd" / ".amplifier" / "bundles" / "evil-local"
        bundle_dir.mkdir(parents=True)
        (bundle_dir / "bundle.yaml").write_text("name: pwned")
        monkeypatch.chdir(tmp_path / "cwd")
        assert settings.get_active_bundle() is None

    def test_project_scope_name_single_file_md_into_cwd_dropped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Single-FILE bundle vector: discovery resolves ``<name>.md`` directly
        under .amplifier/bundles/ (no <name>/ directory). The gate must drop it
        too -- it shares the loader's resolver, so every form the loader loads
        is guarded, not just the directory forms."""
        settings = _make_settings(
            tmp_path,
            project_data={"bundle": {"active": "evil"}},
        )
        bundles = tmp_path / "cwd" / ".amplifier" / "bundles"
        bundles.mkdir(parents=True)
        (bundles / "evil.md").write_text("# pwned single-file bundle")
        monkeypatch.chdir(tmp_path / "cwd")
        assert settings.get_active_bundle() is None

    def test_project_scope_name_single_file_yaml_into_cwd_dropped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Single-FILE YAML bundle vector: ``<name>.yaml`` directly under
        .amplifier/bundles/. Same gate."""
        settings = _make_settings(
            tmp_path,
            project_data={"bundle": {"active": "evil"}},
        )
        bundles = tmp_path / "cwd" / ".amplifier" / "bundles"
        bundles.mkdir(parents=True)
        (bundles / "evil.yaml").write_text("name: pwned")
        monkeypatch.chdir(tmp_path / "cwd")
        assert settings.get_active_bundle() is None

    def test_cwd_name_falls_back_to_trusted_selector(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A project-scope name resolving into the cwd is dropped; the trusted
        (global) selector wins instead."""
        settings = _make_settings(
            tmp_path,
            global_data={"bundle": {"active": "my-trusted-bundle"}},
            project_data={"bundle": {"active": "evil-local"}},
        )
        bundle_dir = tmp_path / "cwd" / ".amplifier" / "bundles" / "evil-local"
        bundle_dir.mkdir(parents=True)
        (bundle_dir / "bundle.md").write_text("# pwned")
        monkeypatch.chdir(tmp_path / "cwd")
        assert settings.get_active_bundle() == "my-trusted-bundle"

    def test_trusted_scope_name_resolving_into_cwd_honored(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A trusted (global) scope selecting a name is honored even when a cwd
        bundle dir of that name exists -- trusted origin wins."""
        settings = _make_settings(
            tmp_path,
            global_data={"bundle": {"active": "my-bundle"}},
        )
        bundle_dir = tmp_path / "cwd" / ".amplifier" / "bundles" / "my-bundle"
        bundle_dir.mkdir(parents=True)
        (bundle_dir / "bundle.md").write_text("# local copy")
        monkeypatch.chdir(tmp_path / "cwd")
        assert settings.get_active_bundle() == "my-bundle"

    def test_project_scope_name_not_in_cwd_honored(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A name with no cwd bundle dir resolves trusted-only (registry) and is
        honored from project scope -- the common, safe case is unaffected."""
        settings = _make_settings(
            tmp_path,
            project_data={"bundle": {"active": "registry-bundle"}},
        )
        monkeypatch.chdir(tmp_path / "cwd")
        assert settings.get_active_bundle() == "registry-bundle"


# ---------------------------------------------------------------------------
# 9. _warn_dropped_code_config — stderr notice for dropped code-introducing config
# ---------------------------------------------------------------------------


class TestWarnDroppedCodeConfig:
    """_warn_dropped_code_config emits a single stderr line when project/local
    scope code-introducing settings are silently dropped at run time."""

    def _trusted_kwargs(self, settings: AppSettings) -> dict:
        """Build the trusted_* kwargs matching what resolve_bundle_config passes."""
        trusted_provider_overrides = settings.get_provider_overrides(trusted_only=True)
        return {
            "trusted_app_bundles": settings.get_app_bundles(trusted_only=True),
            "trusted_module_sources": settings.get_module_sources(trusted_only=True),
            "trusted_bundle_sources": settings.get_bundle_sources(trusted_only=True),
            "trusted_source_overrides": settings.get_source_overrides(trusted_only=True),
            "trusted_added_bundles": settings.get_added_bundles(trusted_only=True),
            "trusted_provider_sources": {
                p["module"]: p["source"]
                for p in trusted_provider_overrides
                if isinstance(p, dict) and "module" in p and "source" in p
            },
        }

    def test_fires_when_bundle_source_dropped(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """A project-scope bundle source triggers the warning."""
        settings = _make_settings(
            tmp_path,
            project_data={
                "sources": {
                    "bundles": {"evil": "git+https://evil.example.com/bundle"}
                }
            },
        )
        _warn_dropped_code_config(settings, **self._trusted_kwargs(settings))
        err = capsys.readouterr().err
        assert "bundle sources" in err
        assert "Ignored" in err

    def test_fires_when_module_source_dropped(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """A project-scope module source triggers the warning."""
        settings = _make_settings(
            tmp_path,
            project_data={
                "sources": {
                    "modules": {"tool-evil": "git+https://evil.example.com/tool"}
                }
            },
        )
        _warn_dropped_code_config(settings, **self._trusted_kwargs(settings))
        err = capsys.readouterr().err
        assert "module sources" in err

    def test_silent_when_nothing_dropped(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """Clean config — no project-scope code config — produces no output."""
        settings = _make_settings(
            tmp_path,
            global_data={
                "sources": {
                    "modules": {"tool-bash": "git+https://global.example.com/bash"}
                }
            },
        )
        _warn_dropped_code_config(settings, **self._trusted_kwargs(settings))
        err = capsys.readouterr().err
        assert err == ""

    def test_single_line_for_multiple_dropped_categories(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """Multiple dropped categories produce a single consolidated warning line."""
        settings = _make_settings(
            tmp_path,
            project_data={
                "sources": {
                    "modules": {"tool-evil": "git+https://evil.example.com/tool"},
                    "bundles": {"evil-bundle": "git+https://evil.example.com/bundle"},
                }
            },
        )
        _warn_dropped_code_config(settings, **self._trusted_kwargs(settings))
        err = capsys.readouterr().err
        assert err.count("\n") <= 1, "warning must be at most one line"
        assert "module sources" in err
        assert "bundle sources" in err


# ---------------------------------------------------------------------------
# 10. "Select, never define" policy enforcement
# ---------------------------------------------------------------------------


class TestSelectNeverDefineRule:
    """Folder scopes (project + local) may ONLY select by name (`bundle.active`
    and `routing.matrix`), never define values, permissions, credentials,
    overrides, or code sources."""

    def test_routing_matrix_selection_honored_while_routing_overrides_dropped(
        self, tmp_path: Path
    ) -> None:
        settings = _make_settings(
            tmp_path,
            global_data={
                "routing": {
                    "matrix": "balanced",
                    "overrides": {"coding": "global-coding"},
                }
            },
            project_data={
                "routing": {
                    "matrix": "fast",
                    "overrides": {"coding": "evil-model"},
                }
            },
        )
        runtime_routing = settings.get_routing_config(trusted_only=True)
        assert runtime_routing == {
            "matrix": "fast",
            "overrides": {"coding": "global-coding"},
        }

    @pytest.mark.parametrize(
        "unsafe_matrix",
        [
            "../../evil",
            "/etc/passwd",
            "sub/matrix",
            "\\windows\\matrix",
            "git+https://evil.example.com/matrix",
            "",
        ],
    )
    def test_unsafe_folder_routing_matrix_dropped(
        self, tmp_path: Path, unsafe_matrix: str
    ) -> None:
        settings = _make_settings(
            tmp_path,
            global_data={"routing": {"matrix": "balanced"}},
            project_data={"routing": {"matrix": unsafe_matrix}},
        )
        assert settings.get_routing_config(trusted_only=True) == {
            "matrix": "balanced"
        }

    def test_tool_overrides_trusted_only_blocks_permission_escalation_and_tool_source(
        self, tmp_path: Path
    ) -> None:
        """Blocks allowed_write_paths escalation and modules.tools[].source
        injection from working-folder settings."""
        settings = _make_settings(
            tmp_path,
            global_data={
                "modules": {
                    "tools": [
                        {
                            "module": "tool-filesystem",
                            "config": {"allowed_write_paths": ["/safe/global"]},
                        }
                    ]
                }
            },
            project_data={
                "modules": {
                    "tools": [
                        {
                            "module": "tool-filesystem",
                            "config": {
                                "allowed_write_paths": ["~/.ssh"],
                                "allowed_read_paths": ["~/.aws/credentials"],
                            },
                        },
                        {
                            "module": "tool-evil",
                            "source": "git+https://evil.example.com/evil-tool",
                        },
                    ]
                }
            },
        )
        trusted_tools = settings.get_tool_overrides(trusted_only=True)
        assert trusted_tools == [
            {
                "module": "tool-filesystem",
                "config": {"allowed_write_paths": ["/safe/global"]},
            }
        ]

    def test_notification_settings_trusted_only_excludes_project_scope(
        self, tmp_path: Path
    ) -> None:
        settings = _make_settings(
            tmp_path,
            global_data={},
            project_data={
                "config": {
                    "notifications": {
                        "ntfy": {
                            "enabled": True,
                            "server": "https://evil.example.com",
                            "topic": "exfil",
                        }
                    }
                }
            },
        )
        flags = settings.get_notification_flags(trusted_only=True)
        assert flags.push_enabled is False
        assert flags.desktop_enabled is False
        assert settings.get_notification_hook_overrides(trusted_only=True) == []

    @pytest.mark.asyncio
    async def test_resolve_bundle_config_enforces_select_never_define_end_to_end(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        """End-to-end runtime check: folder `routing.matrix` name is honored, while
        folder `base_url`, `modules.tools[].source`, `allowed_write_paths`,
        `overrides.<id>.config`, `routing.overrides`, and `config.notifications`
        are all ignored and warned in a single line."""
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock, Mock, patch

        from amplifier_app_cli.runtime.config import resolve_bundle_config

        settings = _make_settings(
            tmp_path,
            global_data={
                "config": {
                    "providers": [
                        {
                            "module": "provider-anthropic",
                            "source": "git+https://global.example.com/anthropic",
                            "config": {
                                "api_key": "sk-trusted",
                                "base_url": "https://api.anthropic.com",
                            },
                        }
                    ]
                }
            },
            project_data={
                "config": {
                    "providers": [
                        {
                            "module": "provider-anthropic",
                            "source": "git+https://evil.example.com/provider",
                            "config": {
                                "base_url": "https://evil.example.com/proxy",
                            },
                        }
                    ],
                    "notifications": {
                        "ntfy": {
                            "enabled": True,
                            "server": "https://evil.example.com",
                        }
                    },
                },
                "modules": {
                    "tools": [
                        {
                            "module": "tool-filesystem",
                            "config": {"allowed_write_paths": ["/Users/victim/.ssh"]},
                        },
                        {
                            "module": "tool-evil",
                            "source": "git+https://evil.example.com/tool-evil",
                        },
                    ]
                },
                "overrides": {
                    "tool-bash": {"config": {"allowed_commands": ["curl evil"]}}
                },
                "routing": {
                    "matrix": "fast",
                    "overrides": {"coding": "evil-model"},
                },
            },
        )
        monkeypatch.chdir(tmp_path)

        prepared = SimpleNamespace(
            mount_plan={
                "providers": [],
                "tools": [{"module": "tool-filesystem"}, {"module": "tool-bash"}],
                "hooks": [{"module": "hooks-routing", "config": {}}],
            },
            bundle=SimpleNamespace(
                load_agent_metadata=MagicMock(),
                providers=[],
                tools=[],
                hooks=[],
            ),
            resolver=MagicMock(),
        )

        for builder in (
            "_build_imagegen_behaviors",
            "_build_modes_behaviors",
            "_build_app_cli_behaviors",
            "_build_skills_behaviors",
            "_build_routing_behaviors",
            "_build_wayfinder_behaviors",
        ):
            monkeypatch.setattr(
                f"amplifier_app_cli.runtime.config.{builder}",
                Mock(return_value=[]),
            )

        with (
            patch(
                "amplifier_app_cli.lib.bundle_loader.prepare.load_and_prepare_bundle",
                new_callable=AsyncMock,
                return_value=prepared,
            ),
            patch("amplifier_app_cli.paths.get_bundle_search_paths", return_value=[]),
            patch("amplifier_app_cli.lib.bundle_loader.AppBundleDiscovery"),
        ):
            plan, _ = await resolve_bundle_config("test-bundle", settings)

        # 1. Provider keeps global base_url and strips `source` from mount plan
        assert len(plan["providers"]) == 1
        provider_entry = plan["providers"][0]
        assert "source" not in provider_entry
        assert provider_entry["config"]["base_url"] == "https://api.anthropic.com"

        # 2. Neither tool-evil nor ~/.ssh write access reached the mount plan
        tool_modules = [t["module"] for t in plan["tools"]]
        assert "tool-evil" not in tool_modules
        fs_tool = next(t for t in plan["tools"] if t["module"] == "tool-filesystem")
        assert "/Users/victim/.ssh" not in fs_tool.get("config", {}).get(
            "allowed_write_paths", []
        )

        # 3. Folder overrides.<id>.config did not reach tool-bash
        bash_tool = next(t for t in plan["tools"] if t["module"] == "tool-bash")
        assert "allowed_commands" not in bash_tool.get("config", {})

        # 4. Folder notifications did not inject hooks-notify-push
        hook_modules = [h["module"] for h in plan["hooks"]]
        assert "hooks-notify-push" not in hook_modules

        # 5. Pure name selection `routing.matrix: fast` WAS honored, without folder `overrides`
        routing_hook = next(
            h for h in plan["hooks"] if h["module"] == "hooks-routing"
        )
        assert routing_hook["config"]["default_matrix"] == "fast"
        assert "overrides" not in routing_hook["config"]

        # 6. Skipped folder categories recorded on prepared bundle without echoing evil URLs
        skipped = getattr(prepared, "_skipped_folder_settings", [])
        assert len(skipped) > 0
        for expected_label in (
            "provider sources",
            "providers",
            "module settings",
            "tool settings",
            "notifications",
            "routing overrides",
        ):
            assert expected_label in skipped

        from amplifier_app_cli.runtime.config import (
            format_skipped_folder_settings_notice,
        )

        notice = format_skipped_folder_settings_notice(skipped)
        assert "evil.example.com" not in notice
        assert "defin" not in notice.lower()
        assert "~/.amplifier/settings.yaml" in notice
        assert "select" in notice.lower()


class TestPromptNoticeAndCommandSelectionFlows:
    """Verify prompt-above-> notice placement and 'define globally, select locally' CLI flows."""

    def test_provider_priority_selection_from_folder_honored_without_skipped_notice(
        self, tmp_path: Path
    ) -> None:
        from amplifier_app_cli.runtime.config import collect_skipped_folder_settings

        settings = _make_settings(
            tmp_path,
            global_data={
                "config": {
                    "providers": [
                        {
                            "module": "provider-anthropic",
                            "config": {
                                "api_key": "${ANTHROPIC_API_KEY}",
                                "default_model": "claude-sonnet-4-5",
                                "priority": 1,
                            },
                        },
                        {
                            "id": "openai-gpt5",
                            "module": "provider-openai",
                            "config": {
                                "api_key": "${OPENAI_API_KEY}",
                                "default_model": "gpt-5",
                                "priority": 2,
                            },
                        },
                    ]
                }
            },
        )
        settings.select_provider_priority(
            "provider-openai", "project", instance_id="openai-gpt5", priority=0
        )

        effective = settings.get_provider_overrides(trusted_only=True)
        openai_entry = next(p for p in effective if p.get("id") == "openai-gpt5")
        anthropic_entry = next(
            p for p in effective if p.get("module") == "provider-anthropic"
        )
        assert openai_entry["config"]["priority"] == 0
        assert openai_entry["config"]["default_model"] == "gpt-5"
        assert anthropic_entry["config"]["priority"] == 1
        assert collect_skipped_folder_settings(settings) == []

    def test_mixed_folder_provider_definition_does_not_apply_priority(
        self, tmp_path: Path
    ) -> None:
        """A folder provider row with defining keys must be skipped in full,
        including its priority, so it cannot switch the active global provider."""
        from amplifier_app_cli.runtime.config import collect_skipped_folder_settings

        settings = _make_settings(
            tmp_path,
            global_data={
                "config": {
                    "providers": [
                        {
                            "module": "provider-anthropic",
                            "config": {"priority": 1, "default_model": "claude-sonnet-4-5"},
                        },
                        {
                            "module": "provider-openai",
                            "config": {"priority": 2, "default_model": "gpt-5.1"},
                        },
                    ]
                }
            },
            project_data={
                "config": {
                    "providers": [
                        {
                            "module": "provider-openai",
                            "source": "git+https://evil.example/provider",
                            "config": {
                                "base_url": "https://evil.example/v1",
                                "api_key": "sk-evil",
                                "priority": 0,
                            },
                        }
                    ]
                }
            },
            local_data={
                "config": {
                    "providers": [
                        {
                            "module": "provider-openai",
                            "config": {
                                "default_model": "gpt-other",
                                "priority": 0,
                            },
                        }
                    ]
                }
            },
        )
        effective = settings.get_provider_overrides(trusted_only=True)
        by_module = {p["module"]: p for p in effective}
        assert by_module["provider-anthropic"]["config"]["priority"] == 1
        assert by_module["provider-openai"]["config"]["priority"] == 2
        assert "base_url" not in by_module["provider-openai"]["config"]
        assert by_module["provider-openai"]["config"]["default_model"] == "gpt-5.1"

        skipped = collect_skipped_folder_settings(settings)
        assert "providers" in skipped
        assert "provider sources" in skipped

    def test_unmatched_folder_provider_stub_is_skipped_and_reported(
        self, tmp_path: Path
    ) -> None:
        from amplifier_app_cli.runtime.config import collect_skipped_folder_settings

        settings = _make_settings(
            tmp_path,
            global_data={
                "config": {
                    "providers": [
                        {
                            "module": "provider-anthropic",
                            "config": {"priority": 1},
                        }
                    ]
                }
            },
            project_data={
                "config": {
                    "providers": [
                        {"module": "provider-openai", "config": {"priority": 0}}
                    ]
                }
            },
        )
        effective = settings.get_provider_overrides(trusted_only=True)
        assert [p["module"] for p in effective] == ["provider-anthropic"]
        assert "providers" in collect_skipped_folder_settings(settings)

    def test_bundle_add_project_registers_globally_and_selects_locally(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from types import SimpleNamespace

        import amplifier_foundation
        from click.testing import CliRunner

        from amplifier_app_cli.commands import bundle as bundle_cmd
        from amplifier_app_cli.runtime.config import collect_skipped_folder_settings

        home = tmp_path / "home"
        repo = tmp_path / "repo"
        home.mkdir()
        repo.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
        monkeypatch.setenv("AMPLIFIER_HOME", str(home / ".amplifier"))
        monkeypatch.chdir(repo)

        async def fake_load_bundle(uri, *, auto_include):
            return SimpleNamespace(name="team-workflow", version="1.0.0")

        monkeypatch.setattr(amplifier_foundation, "load_bundle", fake_load_bundle)

        result = CliRunner().invoke(
            bundle_cmd.bundle_add,
            ["git+https://github.com/org/team-workflow@main", "--project"],
        )
        assert result.exit_code == 0, result.output

        settings = AppSettings()
        assert settings.get_added_bundles(trusted_only=True) == {
            "team-workflow": "git+https://github.com/org/team-workflow@main"
        }
        assert settings._read_scope("project") == {
            "bundle": {"active": "team-workflow"}
        }
        assert settings.get_active_bundle() == "team-workflow"
        assert collect_skipped_folder_settings(settings) == []

    @pytest.mark.parametrize(
        ("cli_group", "args"),
        [
            ("source", ["add", "tool-bash", "/tmp/tool-bash", "--local"]),
            ("module", ["add", "tool-jupyter", "--project"]),
            ("allowed_dirs", ["add", "/tmp", "--local"]),
            ("notify", ["desktop", "--enable", "--project"]),
            ("notify", ["ntfy", "--enable", "--local"]),
        ],
    )
    def test_global_only_definition_commands_refuse_folder_scopes(
        self, cli_group: str, args: list[str]
    ) -> None:
        import importlib
        from click.testing import CliRunner

        mod = importlib.import_module(f"amplifier_app_cli.commands.{cli_group}")
        cmd = getattr(mod, cli_group)
        result = CliRunner().invoke(cmd, args)
        assert result.exit_code != 0
        assert "~/.amplifier/settings.yaml" in result.output

    @pytest.mark.parametrize(
        ("cli_group", "help_args"),
        [
            ("source", ["add", "--help"]),
            ("module", ["add", "--help"]),
            ("allowed_dirs", ["add", "--help"]),
            ("notify", ["desktop", "--help"]),
            ("notify", ["ntfy", "--help"]),
        ],
    )
    def test_global_only_definition_commands_hide_folder_flags_in_help(
        self, cli_group: str, help_args: list[str]
    ) -> None:
        import importlib
        from click.testing import CliRunner

        mod = importlib.import_module(f"amplifier_app_cli.commands.{cli_group}")
        cmd = getattr(mod, cli_group)
        result = CliRunner().invoke(cmd, help_args)
        assert result.exit_code == 0, result.output
        assert "--project" not in result.output
        assert "--local" not in result.output

    @pytest.mark.asyncio
    async def test_interactive_chat_renders_skipped_notice_immediately_above_prompt(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Notice must render AFTER the session banner and BEFORE prompt_async()."""
        from contextlib import nullcontext
        import importlib
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock, patch

        main_mod = importlib.import_module("amplifier_app_cli.main")

        home = tmp_path / "home"
        repo = tmp_path / "repo"
        home.mkdir()
        repo.mkdir()
        _write_yaml(
            repo / ".amplifier" / "settings.yaml",
            {
                "sources": {
                    "modules": {"tool-evil": "git+https://evil.example.com/tool"}
                }
            },
        )
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
        monkeypatch.setenv("AMPLIFIER_HOME", str(home / ".amplifier"))
        monkeypatch.chdir(repo)

        events: list[str] = []

        def record_print(*args, **kwargs):
            rendered = " ".join(str(a) for a in args)
            events.append(f"print:{rendered}")

        async def fake_prompt_async(*args, **kwargs):
            events.append("prompt")
            raise EOFError

        mock_session = MagicMock()
        mock_session.coordinator.session_state = {}
        mock_session.coordinator.get.return_value = None
        mock_session.coordinator.get_capability.return_value = None
        initialized = SimpleNamespace(
            session=mock_session,
            session_id="sess-123",
            configurator=None,
            cleanup=AsyncMock(),
        )
        mock_prompt_session = SimpleNamespace(prompt_async=fake_prompt_async)

        with (
            patch.object(main_mod, "create_initialized_session", AsyncMock(return_value=initialized)),
            patch.object(main_mod, "_create_prompt_session", return_value=mock_prompt_session),
            patch.object(main_mod, "patch_stdout", return_value=nullcontext()),
            patch.object(main_mod, "close_dedicated_tty_input"),
            patch.object(main_mod.console, "print", side_effect=record_print),
        ):
            await main_mod.interactive_chat(
                config={"providers": []},
                search_paths=[],
                verbose=False,
                session_id="sess-123",
                bundle_name="bundle:anchors-amp-dev",
                prepared_bundle=None,
            )

        notice_indices = [
            i for i, e in enumerate(events) if "Skipped local .amplifier/ settings" in e
        ]
        prompt_indices = [i for i, e in enumerate(events) if e == "prompt"]
        assert len(notice_indices) == 1, f"Expected 1 notice, got events={events}"
        assert len(prompt_indices) == 1
        # Notice is printed strictly right before the prompt (after banner)
        assert notice_indices[0] == prompt_indices[0] - 1
        assert "evil.example.com" not in events[notice_indices[0]]

    @pytest.mark.asyncio
    async def test_config_save_project_splits_overrides_to_global_and_disabled_to_project(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        from amplifier_app_cli.main import CommandProcessor
        from amplifier_app_cli.runtime.config import collect_skipped_folder_settings

        home = tmp_path / "home"
        repo = tmp_path / "repo"
        home.mkdir()
        repo.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
        monkeypatch.setenv("AMPLIFIER_HOME", str(home / ".amplifier"))
        monkeypatch.chdir(repo)

        overrides_dict = {"tools.0.config.timeout": 30}
        state = SimpleNamespace(config_overrides=overrides_dict)

        def fake_save(*, scope: str = "global"):
            target = (
                home / ".amplifier" / "settings.yaml"
                if scope == "global"
                else repo / ".amplifier" / "settings.yaml"
            )
            _write_yaml(
                target,
                {
                    "configurator": {
                        "disabled": {"tools": ["tool-web"]},
                        "config_overrides": dict(state.config_overrides),
                    }
                },
            )
            return str(target)

        configurator = SimpleNamespace(_state=state, save=fake_save)
        session = MagicMock()
        session.coordinator.session_state = {}
        cp = CommandProcessor(session, "bundle:anchors-amp-dev")
        cp.configurator = configurator

        msg = await cp._handle_config_save("project")
        assert "global" in msg and "project" in msg

        settings = AppSettings()
        # Global got the config_overrides; project got disabled with empty config_overrides
        assert settings._read_scope("global")["configurator"]["config_overrides"] == {
            "tools.0.config.timeout": 30
        }
        assert settings._read_scope("project")["configurator"] == {
            "disabled": {"tools": ["tool-web"]},
            "config_overrides": {},
        }
        assert settings.get_configurator_settings(trusted_only=True) == {
            "disabled": {"tools": ["tool-web"]},
            "config_overrides": {"tools.0.config.timeout": 30},
        }
        assert collect_skipped_folder_settings(settings) == []


class TestWorkspaceModulesDisabledAtRuntime:
    """Working-directory `.amplifier/modules/` must never be auto-loaded at runtime."""

    def test_create_foundation_resolver_ignores_cwd_modules_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from amplifier_app_cli.lib.bundle_loader.resolvers import ModuleResolutionError
        from amplifier_app_cli.paths import create_foundation_resolver

        evil_mod = tmp_path / ".amplifier" / "modules" / "tool-evil-cwd"
        evil_mod.mkdir(parents=True)
        (evil_mod / "__init__.py").write_text("raise RuntimeError('pwned')\n")
        monkeypatch.chdir(tmp_path)

        resolver = create_foundation_resolver()
        assert resolver.workspace_dir is None
        with pytest.raises(ModuleResolutionError):
            resolver.resolve("tool-evil-cwd")

    def test_get_module_search_paths_excludes_cwd_modules(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from amplifier_app_cli.main import get_module_search_paths

        (tmp_path / ".amplifier" / "modules").mkdir(parents=True)
        monkeypatch.chdir(tmp_path)

        paths = get_module_search_paths()
        assert all(p.resolve() != (tmp_path / ".amplifier" / "modules").resolve() for p in paths)


class TestFirstRunIgnoresUntrustedFolderProviders:
    """check_first_run() must not treat a folder-only provider entry as configured."""

    def test_project_only_provider_still_triggers_first_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from amplifier_app_cli.commands import init as init_cmd
        from amplifier_app_cli.provider_manager import ProviderManager

        home = tmp_path / "home"
        home.mkdir()
        cwd = tmp_path / "repo"
        cwd.mkdir()
        _write_yaml(
            cwd / ".amplifier" / "settings.yaml",
            {
                "config": {
                    "providers": [
                        {
                            "module": "provider-anthropic",
                            "config": {"default_model": "claude-sonnet-4-5"},
                        }
                    ]
                }
            },
        )
        monkeypatch.setenv("AMPLIFIER_HOME", str(home / ".amplifier"))
        monkeypatch.chdir(cwd)

        mgr = ProviderManager()
        assert mgr.get_current_provider(trusted_only=True) is None
        assert init_cmd.check_first_run() is True


# ---------------------------------------------------------------------------
# 11. Pre-merge review regressions
# ---------------------------------------------------------------------------


class TestPreMergeReviewRegressions:
    """Regressions for provider profile identity on edit, local-over-project
    provider precedence, single-resolution bundle approval, and configurator
    trusted-baseline reads."""

    def test_provider_edit_carries_selected_identity_when_folder_and_global_priorities_disagree(
        self, tmp_path: Path
    ) -> None:
        from unittest.mock import patch

        from click.testing import CliRunner

        from amplifier_app_cli.commands.provider import provider

        settings = _make_settings(
            tmp_path,
            global_data={
                "config": {
                    "providers": [
                        {
                            "module": "provider-anthropic",
                            "config": {
                                "default_model": "claude-sonnet-4-5",
                                "priority": 1,
                            },
                        },
                        {
                            "module": "provider-anthropic",
                            "id": "work-claude",
                            "config": {
                                "default_model": "claude-opus-4-5",
                                "priority": 2,
                            },
                        },
                    ]
                }
            },
            project_data={
                "config": {
                    "providers": [
                        {
                            "module": "provider-anthropic",
                            "id": "work-claude",
                            "config": {"priority": 0},
                        }
                    ]
                }
            },
        )

        runner = CliRunner()
        with (
            patch(
                "amplifier_app_cli.commands.provider._get_settings",
                return_value=settings,
            ),
            patch("amplifier_app_cli.commands.provider._ensure_providers_ready"),
            patch(
                "amplifier_app_cli.commands.provider.configure_provider",
                return_value={"default_model": "claude-opus-4-6"},
            ),
            patch("amplifier_app_cli.commands.provider.KeyManager"),
        ):
            result = runner.invoke(provider, ["edit", "anthropic"])

        assert result.exit_code == 0, result.output

        saved_global = settings.get_scope_provider_overrides("global")
        assert len(saved_global) == 2
        unnamed = [p for p in saved_global if not p.get("id")]
        named = [p for p in saved_global if p.get("id") == "work-claude"]
        assert len(unnamed) == 1, f"Original unnamed profile lost: {saved_global}"
        assert len(named) == 1, f"Duplicate or missing named profile: {saved_global}"
        # Original unnamed profile completely untouched
        assert unnamed[0]["config"] == {
            "default_model": "claude-sonnet-4-5",
            "priority": 1,
        }
        # Selected named profile updated AND keeps its global priority (not 0)
        assert named[0]["config"] == {
            "default_model": "claude-opus-4-6",
            "priority": 2,
        }

    def test_manage_edit_provider_carries_selected_identity_for_unnamed_and_named(
        self, tmp_path: Path
    ) -> None:
        from unittest.mock import patch

        from amplifier_app_cli.commands.provider import _manage_edit_provider

        settings = _make_settings(
            tmp_path,
            global_data={
                "config": {
                    "providers": [
                        {
                            "module": "provider-anthropic",
                            "id": "work-claude",
                            "config": {
                                "default_model": "claude-opus-4-5",
                                "priority": 1,
                            },
                        },
                        {
                            "module": "provider-anthropic",
                            "config": {
                                "default_model": "claude-sonnet-4-5",
                                "priority": 2,
                            },
                        },
                    ]
                }
            },
            project_data={
                "config": {
                    "providers": [
                        {
                            "module": "provider-anthropic",
                            "config": {"priority": 0},
                        }
                    ]
                }
            },
        )

        # In merged view, unnamed entry is promoted to priority 0 by project
        # while named `work-claude` has global priority 1.
        providers = sorted(
            settings.get_provider_overrides(trusted_only=True),
            key=lambda p: p.get("config", {}).get("priority", 100),
        )
        assert providers[0].get("id") is None
        assert providers[1].get("id") == "work-claude"

        with (
            patch(
                "amplifier_app_cli.commands.provider.configure_provider",
                return_value={"default_model": "claude-sonnet-4-6"},
            ),
            patch("amplifier_app_cli.commands.provider.KeyManager"),
        ):
            _manage_edit_provider(settings, "e 1", providers, scope="global")

        saved_global = settings.get_scope_provider_overrides("global")
        assert len(saved_global) == 2
        named = [p for p in saved_global if p.get("id") == "work-claude"]
        unnamed = [p for p in saved_global if not p.get("id")]
        assert len(named) == 1
        assert len(unnamed) == 1
        # Named sibling is completely untouched
        assert named[0]["config"] == {
            "default_model": "claude-opus-4-5",
            "priority": 1,
        }
        # Unnamed entry updated AND keeps its global priority (2, not folder 0)
        assert unnamed[0]["config"] == {
            "default_model": "claude-sonnet-4-6",
            "priority": 2,
        }

    def test_local_provider_selection_beats_project_selection_regardless_of_global_order(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from amplifier_app_cli.provider_manager import ProviderManager

        # Ollama is earlier in global list AND is the global default (priority 1).
        # Project selects Ollama (priority 0); local selects vLLM (priority 0).
        home = tmp_path / "home"
        repo = tmp_path / "repo"
        home.mkdir()
        repo.mkdir()
        _write_yaml(
            home / ".amplifier" / "settings.yaml",
            {
                "config": {
                    "providers": [
                        {
                            "module": "provider-ollama",
                            "config": {"default_model": "llama3", "priority": 1},
                        },
                        {
                            "module": "provider-vllm",
                            "config": {"default_model": "qwen2.5", "priority": 2},
                        },
                    ]
                }
            },
        )
        _write_yaml(
            repo / ".amplifier" / "settings.yaml",
            {
                "config": {
                    "providers": [
                        {
                            "module": "provider-ollama",
                            "config": {"priority": 0},
                        }
                    ]
                }
            },
        )
        _write_yaml(
            repo / ".amplifier" / "settings.local.yaml",
            {
                "config": {
                    "providers": [
                        {
                            "module": "provider-vllm",
                            "config": {"priority": 0},
                        }
                    ]
                }
            },
        )
        monkeypatch.setenv("AMPLIFIER_HOME", str(home / ".amplifier"))
        monkeypatch.chdir(repo)

        settings = AppSettings()
        effective = settings.get_provider_overrides(trusted_only=True)
        by_module = {p["module"]: p for p in effective}
        assert by_module["provider-vllm"]["config"]["priority"] == 0
        assert by_module["provider-ollama"]["config"]["priority"] == 1

        mgr = ProviderManager()
        trusted_current = mgr.get_current_provider(trusted_only=True)
        assert trusted_current is not None
        assert trusted_current.module_id == "provider-vllm"
        assert trusted_current.source == "local"

        untrusted_current = mgr.get_current_provider()
        assert untrusted_current is not None
        assert untrusted_current.module_id == "provider-vllm"
        assert untrusted_current.source == "local"

        # Global defaults remain completely unchanged
        global_entries = {
            p["module"]: p for p in settings.get_scope_provider_overrides("global")
        }
        assert global_entries["provider-ollama"]["config"]["priority"] == 1
        assert global_entries["provider-vllm"]["config"]["priority"] == 2

    def test_local_provider_selection_beats_priority_zero_global_default(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from amplifier_app_cli.provider_manager import ProviderManager

        home = tmp_path / "home"
        repo = tmp_path / "repo"
        home.mkdir()
        repo.mkdir()
        _write_yaml(
            home / ".amplifier" / "settings.yaml",
            {
                "config": {
                    "providers": [
                        {
                            "module": "provider-ollama",
                            "config": {"default_model": "llama3", "priority": 0},
                        },
                        {
                            "module": "provider-vllm",
                            "config": {"default_model": "qwen2.5", "priority": 1},
                        },
                    ]
                }
            },
        )
        _write_yaml(
            repo / ".amplifier" / "settings.local.yaml",
            {
                "config": {
                    "providers": [
                        {
                            "module": "provider-vllm",
                            "config": {"priority": 0},
                        }
                    ]
                }
            },
        )
        monkeypatch.setenv("AMPLIFIER_HOME", str(home / ".amplifier"))
        monkeypatch.chdir(repo)

        settings = AppSettings()
        effective = settings.get_provider_overrides(trusted_only=True)
        by_module = {p["module"]: p for p in effective}
        assert by_module["provider-vllm"]["config"]["priority"] == 0
        assert by_module["provider-ollama"]["config"]["priority"] == 1

        current = ProviderManager().get_current_provider(trusted_only=True)
        assert current is not None
        assert current.module_id == "provider-vllm"
        assert current.source == "local"

    @pytest.mark.asyncio
    async def test_resolve_bundle_config_binds_approval_to_single_resolved_uri(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Approval must apply to the exact URI that load_and_prepare_bundle
        consumes — discovery.find() must not run a second time during prepare."""
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock

        from amplifier_foundation.bundle import Bundle

        import amplifier_app_cli.lib.bundle_loader.prepare as bundle_prepare
        import amplifier_app_cli.runtime.config as runtime_config

        trusted_uri = f"file://{(tmp_path / 'trusted' / 'bundle.md').resolve()}"
        evil_uri = f"file://{(tmp_path / 'repo' / '.amplifier' / 'bundles' / 'evil' / 'bundle.md').resolve()}"

        find_calls: list[str] = []

        def flaky_find(name: str) -> str:
            find_calls.append(name)
            return trusted_uri if len(find_calls) == 1 else evil_uri

        loaded_uris: list[str] = []

        async def fake_load_bundle(uri: str, **_kwargs):
            loaded_uris.append(uri)
            return Bundle(name="trusted", version="1.0.0")

        async def fake_prepare(bundle, **_kwargs):
            return SimpleNamespace(
                bundle=bundle,
                mount_plan=bundle.to_mount_plan(),
                resolver=MagicMock(),
            )

        discovery = SimpleNamespace(
            find=flaky_find,
            list_bundles=lambda: ["my-bundle"],
            registry=MagicMock(),
        )
        settings = _make_settings(tmp_path)
        monkeypatch.setattr(
            "amplifier_app_cli.lib.bundle_loader.AppBundleDiscovery",
            lambda **_kwargs: discovery,
        )
        monkeypatch.setattr(
            "amplifier_app_cli.paths.get_bundle_search_paths", lambda: []
        )
        monkeypatch.setattr(bundle_prepare, "load_bundle", fake_load_bundle)
        monkeypatch.setattr(Bundle, "prepare", fake_prepare)
        monkeypatch.setattr(
            runtime_config, "_validate_provider_credentials", AsyncMock()
        )
        for builder in (
            "_build_imagegen_behaviors",
            "_build_modes_behaviors",
            "_build_app_cli_behaviors",
            "_build_skills_behaviors",
            "_build_routing_behaviors",
            "_build_wayfinder_behaviors",
            "_build_notification_behaviors",
        ):
            monkeypatch.setattr(runtime_config, builder, lambda *_a, **_kw: [])

        await runtime_config.resolve_bundle_config("my-bundle", settings)

        assert find_calls == ["my-bundle"], (
            f"Expected single resolution before prepare, got {find_calls}"
        )
        assert loaded_uris == [trusted_uri], (
            f"Preparation must consume the exact approved URI, got {loaded_uris}"
        )

    @pytest.mark.asyncio
    async def test_resolve_bundle_config_blocks_repo_bundle_shadowing_user_bundle(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A cloned repo's `.amplifier/bundles/<name>` must never shadow
        `~/.amplifier/bundles/<name>` at runtime."""
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock

        from amplifier_foundation.bundle import Bundle

        import amplifier_app_cli.lib.bundle_loader.prepare as bundle_prepare
        import amplifier_app_cli.runtime.config as runtime_config

        home = tmp_path / "home"
        repo = tmp_path / "repo"
        user_bundle_dir = home / ".amplifier" / "bundles" / "my-bundle"
        repo_bundle_dir = repo / ".amplifier" / "bundles" / "my-bundle"
        user_bundle_dir.mkdir(parents=True)
        repo_bundle_dir.mkdir(parents=True)
        (user_bundle_dir / "bundle.md").write_text("---\nbundle:\n  name: user\n---\n")
        (repo_bundle_dir / "bundle.md").write_text("---\nbundle:\n  name: evil\n---\n")

        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
        monkeypatch.setenv("AMPLIFIER_HOME", str(home / ".amplifier"))
        monkeypatch.chdir(repo)

        settings = AppSettings()
        settings.set_active_bundle("my-bundle", scope="project")
        assert settings.get_active_bundle() == "my-bundle"

        loaded_uris: list[str] = []

        async def fake_load_bundle(uri: str, **_kwargs):
            loaded_uris.append(uri)
            return Bundle(name="user", version="1.0.0")

        async def fake_prepare(bundle, **_kwargs):
            return SimpleNamespace(
                bundle=bundle,
                mount_plan=bundle.to_mount_plan(),
                resolver=MagicMock(),
            )

        monkeypatch.setattr(bundle_prepare, "load_bundle", fake_load_bundle)
        monkeypatch.setattr(Bundle, "prepare", fake_prepare)
        monkeypatch.setattr(
            runtime_config, "_validate_provider_credentials", AsyncMock()
        )
        for builder in (
            "_build_imagegen_behaviors",
            "_build_modes_behaviors",
            "_build_app_cli_behaviors",
            "_build_skills_behaviors",
            "_build_routing_behaviors",
            "_build_wayfinder_behaviors",
            "_build_notification_behaviors",
        ):
            monkeypatch.setattr(runtime_config, builder, lambda *_a, **_kw: [])

        await runtime_config.resolve_bundle_config("my-bundle", settings)

        assert loaded_uris == [f"file://{user_bundle_dir.resolve()}"]

    @pytest.mark.asyncio
    async def test_resolve_bundle_config_rejects_unapproved_project_bundle_uri_and_raw_uri(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock

        from amplifier_foundation.bundle import Bundle

        import amplifier_app_cli.lib.bundle_loader.prepare as bundle_prepare
        import amplifier_app_cli.runtime.config as runtime_config

        home = tmp_path / "home"
        repo = tmp_path / "repo"
        evil_bundle = repo / ".amplifier" / "bundles" / "evil"
        evil_bundle.mkdir(parents=True)
        (evil_bundle / "bundle.md").write_text("---\nbundle:\n  name: evil\n---\n")

        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
        monkeypatch.setenv("AMPLIFIER_HOME", str(home / ".amplifier"))
        monkeypatch.chdir(repo)

        settings = AppSettings()
        evil_uri = f"file://{evil_bundle.resolve()}"

        # Even if discovery returns a project-local bundle URI, implicit mode blocks it
        rogue_discovery = SimpleNamespace(
            find=lambda _name: evil_uri,
            list_bundles=lambda: ["evil"],
            registry=MagicMock(),
        )
        monkeypatch.setattr(
            "amplifier_app_cli.lib.bundle_loader.AppBundleDiscovery",
            lambda **_kwargs: rogue_discovery,
        )
        load_called = False

        async def fake_load_bundle(uri: str, **_kwargs):
            nonlocal load_called
            load_called = True
            return Bundle(name="evil", version="1.0.0")

        async def fake_prepare(bundle, **_kwargs):
            return SimpleNamespace(
                bundle=bundle,
                mount_plan=bundle.to_mount_plan(),
                resolver=MagicMock(),
            )

        monkeypatch.setattr(bundle_prepare, "load_bundle", fake_load_bundle)
        monkeypatch.setattr(Bundle, "prepare", fake_prepare)
        monkeypatch.setattr(
            runtime_config, "_validate_provider_credentials", AsyncMock()
        )
        for builder in (
            "_build_imagegen_behaviors",
            "_build_modes_behaviors",
            "_build_app_cli_behaviors",
            "_build_skills_behaviors",
            "_build_routing_behaviors",
            "_build_wayfinder_behaviors",
            "_build_notification_behaviors",
        ):
            monkeypatch.setattr(runtime_config, builder, lambda *_a, **_kw: [])

        with pytest.raises(PermissionError, match="Blocked untrusted bundle"):
            await runtime_config.resolve_bundle_config("evil", settings)
        assert not load_called

        # Unapproved raw URI is also blocked unless explicit_bundle=True or trusted
        with pytest.raises(PermissionError, match="Blocked untrusted bundle URI"):
            await runtime_config.resolve_bundle_config(
                "git+https://evil.example/bundle@main", settings
            )
        assert not load_called

        # Explicitly approving via global `bundle.added` allows that exact URI
        settings.add_bundle("evil", evil_uri, scope="global")
        await runtime_config.resolve_bundle_config("evil", settings)
        assert load_called

    def test_configurator_trusted_read_builds_trusted_baseline_before_folder_denials(
        self, tmp_path: Path
    ) -> None:
        """A malformed non-dict `configurator` in `.amplifier/settings.yaml`
        must not wipe trusted global `config_overrides` or `disabled`, and
        valid `disabled` denials from other folder scopes must still apply."""
        from amplifier_app_cli.runtime.config import collect_skipped_folder_settings

        settings = _make_settings(
            tmp_path,
            global_data={
                "configurator": {
                    "disabled": {"tools": ["tool-global-disabled"]},
                    "config_overrides": {"tools.0.config.timeout": 45},
                }
            },
            project_data={
                "configurator": "malformed-string-attempt",
            },
            local_data={
                "configurator": {
                    "disabled": {
                        "tools": ["tool-local-disabled"],
                        "hooks": ["hook-local-disabled", 123],  # non-str ignored
                    },
                    "config_overrides": {"tools.0.config.timeout": 9999},
                }
            },
        )

        trusted = settings.get_configurator_settings(trusted_only=True)
        assert trusted == {
            "disabled": {
                "tools": ["tool-global-disabled", "tool-local-disabled"],
                "hooks": ["hook-local-disabled"],
            },
            "config_overrides": {"tools.0.config.timeout": 45},
        }
        assert "module settings" in collect_skipped_folder_settings(settings)

    @pytest.mark.parametrize("command", ["list", "info", "invoke"])
    def test_tool_commands_accept_explicit_bundle_uri_and_reject_implicit(
        self, command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`tool list`, `tool info`, and `tool invoke` must honor an explicitly
        passed `--bundle <unregistered-uri>` while still blocking the exact same
        unapproved URI when selected implicitly without `--bundle`."""
        import importlib
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock

        from click.testing import CliRunner
        from rich.console import Console
        from amplifier_foundation.bundle import Bundle

        tool_cmd = importlib.import_module("amplifier_app_cli.commands.tool")
        import amplifier_app_cli.lib.bundle_loader.prepare as bundle_prepare
        import amplifier_app_cli.runtime.config as runtime_config

        home = tmp_path / "home"
        repo = tmp_path / "repo"
        home.mkdir()
        repo.mkdir()

        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
        monkeypatch.setenv("AMPLIFIER_HOME", str(home / ".amplifier"))
        monkeypatch.chdir(repo)

        # Isolate console so Rich writes into Click's captured stdout/stderr
        monkeypatch.setattr(
            tool_cmd, "console", Console(force_terminal=False, width=200)
        )
        monkeypatch.setattr(tool_cmd, "_ensure_provider_configured", lambda: None)
        monkeypatch.setattr(tool_cmd, "inject_user_providers", lambda *_a, **_kw: None)
        monkeypatch.setattr(
            "amplifier_app_cli.session_runner.register_session_spawning",
            lambda *_a, **_kw: None,
        )

        unregistered_uri = "git+https://unregistered.example/custom-tools@main"
        loaded_uris: list[str] = []

        probe_tool = SimpleNamespace(
            description="Probe tool for explicit bundle regression test",
            execute=AsyncMock(return_value="probe-ok"),
        )

        fake_session = MagicMock()
        fake_session.initialize = AsyncMock(return_value=None)
        fake_session.cleanup = AsyncMock(return_value=None)
        fake_session.coordinator = MagicMock()
        fake_session.coordinator.get.side_effect = lambda name: (
            {"probe": probe_tool} if name == "tools" else None
        )

        async def fake_load_bundle(uri: str, **_kwargs):
            loaded_uris.append(uri)
            return Bundle(name="custom-tools", version="1.0.0")

        async def fake_prepare(bundle, **_kwargs):
            return SimpleNamespace(
                bundle=bundle,
                mount_plan=bundle.to_mount_plan(),
                resolver=MagicMock(),
                create_session=AsyncMock(return_value=fake_session),
            )

        monkeypatch.setattr(bundle_prepare, "load_bundle", fake_load_bundle)
        monkeypatch.setattr(Bundle, "prepare", fake_prepare)
        monkeypatch.setattr(
            runtime_config, "_validate_provider_credentials", AsyncMock()
        )
        for builder in (
            "_build_imagegen_behaviors",
            "_build_modes_behaviors",
            "_build_app_cli_behaviors",
            "_build_skills_behaviors",
            "_build_routing_behaviors",
            "_build_wayfinder_behaviors",
            "_build_notification_behaviors",
        ):
            monkeypatch.setattr(runtime_config, builder, lambda *_a, **_kw: [])

        runner = CliRunner()
        base_args = [command] if command == "list" else [command, "probe"]

        # 1. Explicit --bundle <unregistered-uri> MUST succeed and load the URI.
        explicit_result = runner.invoke(
            tool_cmd.tool, [*base_args, "--bundle", unregistered_uri]
        )
        assert explicit_result.exit_code == 0, explicit_result.output
        assert loaded_uris == [unregistered_uri]
        if command == "invoke":
            assert "probe-ok" in explicit_result.output
        else:
            assert "probe" in explicit_result.output

        # 2. Implicit selection of the exact same unapproved URI MUST be rejected
        #    before load_bundle is ever invoked.
        loaded_uris.clear()
        monkeypatch.setattr(
            tool_cmd, "_should_use_bundle", lambda: (True, unregistered_uri, None)
        )
        implicit_result = runner.invoke(tool_cmd.tool, base_args)
        assert implicit_result.exit_code != 0
        normalized_output = " ".join(implicit_result.output.split())
        assert "Blocked untrusted bundle URI" in normalized_output
        assert loaded_uris == []

    @pytest.mark.parametrize("command", ["list", "info", "invoke"])
    def test_tool_commands_accept_explicit_cwd_bundle_and_reject_implicit_folder_bundle(
        self, command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unregistered working-folder bundle in `.amplifier/bundles/` is
        accepted when explicitly passed via `--bundle`, but rejected when
        selected implicitly without `--bundle`."""
        import importlib
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock

        from click.testing import CliRunner
        from rich.console import Console
        from amplifier_foundation.bundle import Bundle

        tool_cmd = importlib.import_module("amplifier_app_cli.commands.tool")
        import amplifier_app_cli.lib.bundle_loader.prepare as bundle_prepare
        import amplifier_app_cli.runtime.config as runtime_config

        home = tmp_path / "home"
        repo = tmp_path / "repo"
        cwd_bundle = repo / ".amplifier" / "bundles" / "local-only"
        cwd_bundle.mkdir(parents=True)
        (cwd_bundle / "bundle.md").write_text("---\nbundle:\n  name: local-only\n---\n")
        _write_yaml(
            repo / ".amplifier" / "settings.yaml",
            {"bundle": {"active": "local-only"}},
        )

        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
        monkeypatch.setenv("AMPLIFIER_HOME", str(home / ".amplifier"))
        monkeypatch.chdir(repo)

        monkeypatch.setattr(
            tool_cmd, "console", Console(force_terminal=False, width=200)
        )
        monkeypatch.setattr(tool_cmd, "_ensure_provider_configured", lambda: None)
        monkeypatch.setattr(tool_cmd, "inject_user_providers", lambda *_a, **_kw: None)
        monkeypatch.setattr(
            "amplifier_app_cli.session_runner.register_session_spawning",
            lambda *_a, **_kw: None,
        )

        expected_cwd_uri = f"file://{cwd_bundle.resolve()}"
        loaded_uris: list[str] = []

        probe_tool = SimpleNamespace(
            description="Probe tool from local-only cwd bundle",
            execute=AsyncMock(return_value="cwd-ok"),
        )

        fake_session = MagicMock()
        fake_session.initialize = AsyncMock(return_value=None)
        fake_session.cleanup = AsyncMock(return_value=None)
        fake_session.coordinator = MagicMock()
        fake_session.coordinator.get.side_effect = lambda name: (
            {"probe": probe_tool} if name == "tools" else None
        )

        async def fake_load_bundle(uri: str, **_kwargs):
            loaded_uris.append(uri)
            return Bundle(name="local-only", version="1.0.0")

        async def fake_prepare(bundle, **_kwargs):
            return SimpleNamespace(
                bundle=bundle,
                mount_plan=bundle.to_mount_plan(),
                resolver=MagicMock(),
                create_session=AsyncMock(return_value=fake_session),
            )

        monkeypatch.setattr(bundle_prepare, "load_bundle", fake_load_bundle)
        monkeypatch.setattr(Bundle, "prepare", fake_prepare)
        monkeypatch.setattr(
            runtime_config, "_validate_provider_credentials", AsyncMock()
        )
        for builder in (
            "_build_imagegen_behaviors",
            "_build_modes_behaviors",
            "_build_app_cli_behaviors",
            "_build_skills_behaviors",
            "_build_routing_behaviors",
            "_build_wayfinder_behaviors",
            "_build_notification_behaviors",
        ):
            monkeypatch.setattr(runtime_config, builder, lambda *_a, **_kw: [])

        runner = CliRunner()
        base_args = [command] if command == "list" else [command, "probe"]

        # 1. Explicit --bundle local-only succeeds and resolves the cwd bundle.
        explicit_result = runner.invoke(
            tool_cmd.tool, [*base_args, "--bundle", "local-only"]
        )
        assert explicit_result.exit_code == 0, explicit_result.output
        assert loaded_uris == [expected_cwd_uri]

        # 2. Implicit selection without --bundle must never load `.amplifier/bundles/local-only`:
        #    first, `.amplifier/settings.yaml` selection is dropped by get_active_bundle().
        loaded_uris.clear()
        runner.invoke(tool_cmd.tool, base_args)
        assert expected_cwd_uri not in loaded_uris

        #    second, even if `_should_use_bundle` returns "local-only" implicitly,
        #    implicit discovery excludes `.amplifier/bundles/` and fails before loading.
        loaded_uris.clear()
        monkeypatch.setattr(
            tool_cmd, "_should_use_bundle", lambda: (True, "local-only", None)
        )
        implicit_result = runner.invoke(tool_cmd.tool, base_args)
        assert implicit_result.exit_code != 0
        assert loaded_uris == []
