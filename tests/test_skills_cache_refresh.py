"""Tests for skills cache refresh in amplifier update command."""

import json
import subprocess
from unittest.mock import patch

import pytest
from rich.console import Console


def test_refresh_skills_cache_empty_dir_no_error(tmp_path):
    """_refresh_skills_cache returns gracefully when skills cache directory is empty."""
    from amplifier_app_cli.commands.update import _refresh_skills_cache

    # Create an empty skills cache directory
    skills_dir = tmp_path / ".amplifier" / "cache" / "skills"
    skills_dir.mkdir(parents=True)

    console = Console(quiet=True)

    with patch("pathlib.Path.home", return_value=tmp_path):
        _refresh_skills_cache(console)  # Should not raise


@pytest.mark.parametrize(
    ("git_url", "ref"),
    [
        ("https://example.invalid/team/skills.git", "main"),
        ("ssh://git@example.invalid/team/skills.git", "feature/skills"),
        ("git@example.invalid:team/skills.git", "release-v1"),
        ("../local skills", "topic'with-quotes"),
    ],
)
def test_refresh_skills_cache_preserves_positional_arguments(tmp_path, git_url, ref):
    """Updating a stale cache preserves source data after Git option boundaries."""
    from amplifier_app_cli.commands.update import _refresh_skills_cache

    home = tmp_path / "amplifier-home"
    cached_repo = home / "cache" / "skills" / "example-cache"
    cached_repo.mkdir(parents=True)
    old_sha = "a" * 40
    new_sha = "b" * 40
    meta_path = cached_repo / ".amplifier_cache_meta.json"
    meta_path.write_text(
        json.dumps({"git_url": git_url, "ref": ref, "commit": old_sha}),
        encoding="utf-8",
    )
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        if argv[:2] == ["git", "ls-remote"]:
            assert argv == ["git", "ls-remote", "--", git_url, ref]
            return subprocess.CompletedProcess(argv, 0, f"{new_sha}\trefs/heads/main\n", "")
        if argv[:2] == ["git", "clone"]:
            assert argv == [
                "git", "clone", "--depth", "1", "--branch", ref,
                "--", git_url, str(cached_repo),
            ]
            assert not cached_repo.exists()
            cached_repo.mkdir()
            return subprocess.CompletedProcess(argv, 0, "", "")
        assert argv == ["git", "rev-parse", "HEAD"]
        assert kwargs["cwd"] == str(cached_repo)
        return subprocess.CompletedProcess(argv, 0, f"{new_sha}\n", "")

    with (
        patch("amplifier_app_cli.commands.update.get_amplifier_home", return_value=home),
        patch("subprocess.run", side_effect=run),
    ):
        _refresh_skills_cache(Console(quiet=True))

    assert len(calls) == 3
    metadata = json.loads(meta_path.read_text(encoding="utf-8"))
    assert metadata["git_url"] == git_url
    assert metadata["ref"] == ref
    assert metadata["commit"] == new_sha


def test_refresh_skills_cache_fresh_and_legacy_entries_are_preserved(tmp_path):
    """A fresh clone and a legacy entry without metadata are not recreated."""
    from amplifier_app_cli.commands.update import _refresh_skills_cache

    home = tmp_path / "amplifier-home"
    skills_dir = home / "cache" / "skills"
    cached_repo = skills_dir / "fresh"
    cached_repo.mkdir(parents=True)
    legacy = skills_dir / "legacy"
    legacy.mkdir()
    sentinel = legacy / "keep.txt"
    sentinel.write_text("unchanged", encoding="utf-8")
    git_url = "https://example.invalid/team/skills.git"
    sha = "a" * 40
    metadata = json.dumps({"git_url": git_url, "ref": "main", "commit": sha})
    meta_path = cached_repo / ".amplifier_cache_meta.json"
    meta_path.write_text(metadata, encoding="utf-8")

    with (
        patch("amplifier_app_cli.commands.update.get_amplifier_home", return_value=home),
        patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, f"{sha}\trefs/heads/main\n", ""),
        ) as run,
    ):
        _refresh_skills_cache(Console(quiet=True))

    assert run.call_count == 1
    assert run.call_args.args[0] == ["git", "ls-remote", "--", git_url, "main"]
    assert meta_path.read_text(encoding="utf-8") == metadata
    assert sentinel.read_text(encoding="utf-8") == "unchanged"


def test_refresh_skills_cache_missing_dir_no_error(tmp_path):
    """_refresh_skills_cache returns gracefully when skills cache dir does not exist."""
    from amplifier_app_cli.commands.update import _refresh_skills_cache

    # Do NOT create the directory -- function should return early without error
    console = Console(quiet=True)

    with patch("pathlib.Path.home", return_value=tmp_path):
        _refresh_skills_cache(console)  # Should not raise
