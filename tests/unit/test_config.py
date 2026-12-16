from __future__ import annotations

import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from atlassian_skills.core.config import (
    AuthConfig,
    Config,
    Profile,
    get_env_auth_method,
    get_env_token,
    get_env_user,
    get_profile,
    load_config,
    save_config,
)
from atlassian_skills.core.errors import AtlasError


class TestConfigDefaults:
    def test_auth_config_defaults(self) -> None:
        auth = AuthConfig()
        assert auth.jira == "pat"
        assert auth.confluence == "pat"
        assert auth.bitbucket == "pat"
        assert auth.bamboo == "basic"

    def test_profile_defaults(self) -> None:
        profile = Profile()
        assert profile.jira_url is None
        assert profile.confluence_url is None
        assert profile.bitbucket_url is None
        assert profile.bamboo_url is None
        assert profile.storage == "env"
        assert isinstance(profile.auth, AuthConfig)

    def test_config_defaults(self) -> None:
        config = Config()
        assert config.default_profile == "default"
        assert config.attachment_writer == "native"
        assert config.profiles == {}


class TestLoadConfig:
    def test_missing_file_returns_empty_config(self, tmp_path: Path) -> None:
        config = load_config(tmp_path / "nonexistent.toml")
        assert isinstance(config, Config)
        assert config.default_profile == "default"
        assert config.profiles == {}

    def test_load_minimal_toml(self, tmp_path: Path) -> None:
        toml_file = tmp_path / "config.toml"
        toml_file.write_text('default_profile = "work"\n')
        config = load_config(toml_file)
        assert config.default_profile == "work"

    def test_load_profile_from_toml(self, tmp_path: Path) -> None:
        toml_file = tmp_path / "config.toml"
        toml_file.write_text('[profiles.corp]\njira_url = "https://jira.corp.example.com"\n')
        config = load_config(toml_file)
        assert "corp" in config.profiles
        assert config.profiles["corp"].jira_url == "https://jira.corp.example.com"


class TestSaveConfig:
    def test_round_trip(self, tmp_path: Path) -> None:
        path = tmp_path / "config.toml"
        original = Config(
            default_profile="corp",
            attachment_writer="compatible",
            profiles={
                "corp": Profile(
                    jira_url="https://jira.corp.example.com",
                    confluence_url="https://confluence.corp.example.com",
                    storage="keyring",
                )
            },
        )
        save_config(original, path)
        loaded = load_config(path)
        assert loaded.default_profile == "corp"
        assert loaded.attachment_writer == "compatible"
        assert loaded.profiles["corp"].jira_url == "https://jira.corp.example.com"
        assert loaded.profiles["corp"].confluence_url == "https://confluence.corp.example.com"
        assert loaded.profiles["corp"].storage == "keyring"

    def test_creates_parent_directories(self, tmp_path: Path) -> None:
        path = tmp_path / "nested" / "dir" / "config.toml"
        save_config(Config(), path)
        assert path.exists()

    def test_empty_config_round_trip(self, tmp_path: Path) -> None:
        path = tmp_path / "config.toml"
        save_config(Config(), path)
        loaded = load_config(path)
        assert loaded.default_profile == "default"
        assert loaded.attachment_writer == "native"
        assert loaded.profiles == {}


class TestConfigCliAttachmentWriter:
    def test_set_and_get_attachment_writer(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from atlassian_skills.cli.main import app

        monkeypatch.setattr("atlassian_skills.core.config.config_path", lambda: tmp_path / "config.toml")
        runner = CliRunner()

        set_result = runner.invoke(app, ["config", "set", "attachment_writer", "compatible"])
        get_result = runner.invoke(app, ["config", "get", "attachment_writer"])

        assert set_result.exit_code == 0, set_result.output
        assert get_result.exit_code == 0
        assert get_result.output.strip() == "compatible"

    def test_rejects_invalid_attachment_writer(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from atlassian_skills.cli.main import app

        monkeypatch.setattr("atlassian_skills.core.config.config_path", lambda: tmp_path / "config.toml")
        result = CliRunner().invoke(app, ["config", "set", "attachment_writer", "automatic"])

        assert result.exit_code == 1
        assert "Invalid value" in result.output
        assert load_config(tmp_path / "config.toml").attachment_writer == "native"


class TestGetProfile:
    def test_returns_named_profile(self) -> None:
        config = Config(
            profiles={
                "corp": Profile(jira_url="https://jira.corp.example.com"),
            }
        )
        profile = get_profile(config, "corp")
        assert profile.jira_url == "https://jira.corp.example.com"

    def test_returns_default_profile_when_name_is_none(self) -> None:
        config = Config(
            default_profile="corp",
            profiles={
                "corp": Profile(jira_url="https://jira.corp.example.com"),
            },
        )
        profile = get_profile(config)
        assert profile.jira_url == "https://jira.corp.example.com"

    def test_returns_empty_profile_for_missing_name(self) -> None:
        config = Config()
        profile = get_profile(config, "nonexistent")
        assert isinstance(profile, Profile)
        assert profile.jira_url is None

    def test_returns_empty_profile_when_default_not_found(self) -> None:
        config = Config(default_profile="missing")
        profile = get_profile(config)
        assert isinstance(profile, Profile)
        assert profile.jira_url is None


class TestEnvVars:
    def test_get_env_token(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATLS_CORP_JIRA_TOKEN", "secret-pat")
        assert get_env_token("corp", "jira") == "secret-pat"

    def test_get_env_token_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATLS_CORP_JIRA_TOKEN", raising=False)
        monkeypatch.delenv("JIRA_PERSONAL_TOKEN", raising=False)
        assert get_env_token("corp", "jira") is None

    def test_get_env_token_case_insensitive_input(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATLS_CORP_CONFLUENCE_TOKEN", "conf-token")
        assert get_env_token("Corp", "Confluence") == "conf-token"

    def test_get_env_user(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATLS_CORP_JIRA_USER", "jdoe")
        assert get_env_user("corp", "jira") == "jdoe"

    def test_get_env_user_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATLS_CORP_JIRA_USER", raising=False)
        assert get_env_user("corp", "jira") is None

    def test_get_env_auth_method(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATLS_CORP_BITBUCKET_AUTH", "basic")
        assert get_env_auth_method("corp", "bitbucket") == "basic"

    def test_get_env_auth_method_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATLS_CORP_BITBUCKET_AUTH", raising=False)
        assert get_env_auth_method("corp", "bitbucket") is None


class TestLegacyEnvVarFallback:
    """Legacy mcp-atlassian env var compatibility (JIRA_PERSONAL_TOKEN, etc.)."""

    def test_jira_legacy_token_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATLS_DEFAULT_JIRA_TOKEN", raising=False)
        monkeypatch.setenv("JIRA_PERSONAL_TOKEN", "legacy-jira-pat")
        assert get_env_token("default", "jira") == "legacy-jira-pat"

    def test_confluence_legacy_token_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATLS_DEFAULT_CONFLUENCE_TOKEN", raising=False)
        monkeypatch.setenv("CONFLUENCE_PERSONAL_TOKEN", "legacy-conf-pat")
        assert get_env_token("default", "confluence") == "legacy-conf-pat"

    def test_atls_var_takes_priority_over_legacy(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATLS_CORP_JIRA_TOKEN", "new-pat")
        monkeypatch.setenv("JIRA_PERSONAL_TOKEN", "legacy-pat")
        assert get_env_token("corp", "jira") == "new-pat"

    def test_bitbucket_legacy_token_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATLS_DEFAULT_BITBUCKET_TOKEN", raising=False)
        monkeypatch.setenv("BITBUCKET_TOKEN", "legacy-bb-pat")
        assert get_env_token("default", "bitbucket") == "legacy-bb-pat"

    def test_legacy_fallback_case_insensitive_product(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATLS_DEFAULT_JIRA_TOKEN", raising=False)
        monkeypatch.setenv("JIRA_PERSONAL_TOKEN", "legacy-pat")
        assert get_env_token("default", "Jira") == "legacy-pat"


class TestLoadConfigExpanded:
    def test_load_config_valid_toml(self, tmp_path: Path) -> None:
        """Write a valid config.toml to tmp, load it and verify fields."""
        toml_file = tmp_path / "config.toml"
        toml_file.write_bytes(
            b'default_profile = "corp"\n'
            b"[profiles.corp]\n"
            b'jira_url = "https://jira.example.com"\n'
            b'confluence_url = "https://confluence.example.com"\n'
            b'storage = "keyring"\n'
        )
        config = load_config(toml_file)
        assert config.default_profile == "corp"
        assert "corp" in config.profiles
        assert config.profiles["corp"].jira_url == "https://jira.example.com"
        assert config.profiles["corp"].confluence_url == "https://confluence.example.com"
        assert config.profiles["corp"].storage == "keyring"

    def test_load_config_missing_file_returns_default(self, tmp_path: Path) -> None:
        """Nonexistent path returns a default Config with sensible defaults."""
        config = load_config(tmp_path / "does_not_exist.toml")
        assert isinstance(config, Config)
        assert config.default_profile == "default"
        assert config.profiles == {}

    def test_load_config_invalid_toml_raises(self, tmp_path: Path) -> None:
        """Malformed TOML should raise an error (not return silently)."""
        toml_file = tmp_path / "bad.toml"
        toml_file.write_bytes(b"default_profile = [unclosed\n")
        with pytest.raises((ValueError, OSError)):
            load_config(toml_file)

    def test_load_config_multiple_profiles(self, tmp_path: Path) -> None:
        """Config with 2+ profiles loads all profiles correctly."""
        toml_file = tmp_path / "config.toml"
        toml_file.write_bytes(
            b'default_profile = "work"\n'
            b"[profiles.work]\n"
            b'jira_url = "https://jira.work.com"\n'
            b"[profiles.personal]\n"
            b'jira_url = "https://jira.personal.com"\n'
            b'confluence_url = "https://confluence.personal.com"\n'
        )
        config = load_config(toml_file)
        assert "work" in config.profiles
        assert "personal" in config.profiles
        assert config.profiles["work"].jira_url == "https://jira.work.com"
        assert config.profiles["personal"].confluence_url == "https://confluence.personal.com"


class TestGetProfileExpanded:
    def test_get_profile_default_key(self) -> None:
        """No profile name specified → falls back to config.default_profile."""
        config = Config(
            default_profile="corp",
            profiles={"corp": Profile(jira_url="https://jira.corp.com")},
        )
        profile = get_profile(config)
        assert profile.jira_url == "https://jira.corp.com"

    def test_get_profile_cli_override(self) -> None:
        """Explicit name argument overrides the default_profile."""
        config = Config(
            default_profile="default",
            profiles={
                "default": Profile(jira_url="https://jira.default.com"),
                "staging": Profile(jira_url="https://jira.staging.com"),
            },
        )
        profile = get_profile(config, "staging")
        assert profile.jira_url == "https://jira.staging.com"


class TestConfigModelFields:
    def test_config_model_defaults(self) -> None:
        """Config() has sensible defaults without any arguments."""
        config = Config()
        assert config.default_profile == "default"
        assert isinstance(config.profiles, dict)
        assert len(config.profiles) == 0

    def test_profile_model_fields(self) -> None:
        """Profile exposes all expected URL and auth fields."""
        profile = Profile()
        assert hasattr(profile, "jira_url")
        assert hasattr(profile, "confluence_url")
        assert hasattr(profile, "bitbucket_url")
        assert hasattr(profile, "bamboo_url")
        assert hasattr(profile, "auth")
        assert hasattr(profile, "storage")
        assert hasattr(profile, "ca_bundle")
        assert profile.ca_bundle is None

    def test_profile_storage_field_accepts_env(self) -> None:
        profile = Profile(storage="env")
        assert profile.storage == "env"

    def test_profile_storage_field_accepts_keyring(self) -> None:
        profile = Profile(storage="keyring")
        assert profile.storage == "keyring"

    def test_profile_storage_field_accepts_plaintext(self) -> None:
        profile = Profile(storage="plaintext")
        assert profile.storage == "plaintext"

    def test_auth_config_nested_in_profile(self) -> None:
        """Profile.auth is an AuthConfig with correct defaults."""
        profile = Profile()
        assert isinstance(profile.auth, AuthConfig)
        assert profile.auth.jira == "pat"
        assert profile.auth.bamboo == "basic"


class TestEnvVarPatterns:
    def test_get_env_token_pattern(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """ATLS_{PROFILE}_{PRODUCT}_TOKEN pattern is respected."""
        monkeypatch.setenv("ATLS_STAGING_CONFLUENCE_TOKEN", "staging-token")
        assert get_env_token("staging", "confluence") == "staging-token"

    def test_get_env_user_pattern(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """ATLS_{PROFILE}_{PRODUCT}_USER pattern is respected."""
        monkeypatch.setenv("ATLS_PROD_JIRA_USER", "produser")
        assert get_env_user("prod", "jira") == "produser"

    def test_get_env_auth_method_pattern(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """ATLS_{PROFILE}_{PRODUCT}_AUTH pattern is respected."""
        monkeypatch.setenv("ATLS_CORP_BAMBOO_AUTH", "basic")
        assert get_env_auth_method("corp", "bamboo") == "basic"

    def test_get_env_base_url_pattern_naming(self) -> None:
        """URL env var naming convention: ATLS_{PROFILE}_{PRODUCT}_URL.

        Documents the expected naming pattern even though no dedicated
        get_env_base_url helper exists yet — callers use os.environ directly.
        """

        profile = "corp"
        product = "jira"
        expected_key = f"ATLS_{profile.upper()}_{product.upper()}_URL"
        assert expected_key == "ATLS_CORP_JIRA_URL"

    def test_get_env_token_missing_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATLS_STAGING_BAMBOO_TOKEN", raising=False)
        assert get_env_token("staging", "bamboo") is None

    def test_get_env_user_missing_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATLS_STAGING_BAMBOO_USER", raising=False)
        assert get_env_user("staging", "bamboo") is None


class TestSaveConfigExpanded:
    def test_config_set_creates_key(self, tmp_path: Path) -> None:
        """save_config creates a new profile key when it did not exist before."""
        path = tmp_path / "config.toml"
        config = Config(profiles={"corp": Profile(jira_url="https://jira.corp.com")})
        save_config(config, path)
        loaded = load_config(path)
        assert "corp" in loaded.profiles
        assert loaded.profiles["corp"].jira_url == "https://jira.corp.com"

    def test_config_set_nested_key(self, tmp_path: Path) -> None:
        """save_config persists nested auth config correctly."""
        path = tmp_path / "config.toml"
        from atlassian_skills.core.config import AuthConfig

        config = Config(
            profiles={
                "corp": Profile(
                    jira_url="https://jira.corp.com",
                    auth=AuthConfig(jira="basic", confluence="basic"),
                )
            }
        )
        save_config(config, path)
        loaded = load_config(path)
        assert loaded.profiles["corp"].auth.jira == "basic"
        assert loaded.profiles["corp"].auth.confluence == "basic"


# --------------------------------------------------------------------------
# `config set` / `config get` and the file on disk
# --------------------------------------------------------------------------

#: The keys that decide where atls connects and how it obtains a credential. Written out
#: rather than derived from the code under test; `test_every_url_and_command_field_is_listed`
#: keeps the list complete when `Profile` grows a field.
_SENSITIVE_PROFILE_FIELDS = (
    "jira_url",
    "confluence_url",
    "bitbucket_url",
    "bamboo_url",
    "storage",
    "credential_command",
    "jira_command",
    "confluence_command",
    "bitbucket_command",
    "ca_bundle",
)

_SENSITIVE_VALUES = {"storage": "command"}


@pytest.fixture
def isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A private HOME/XDG tree; the user's real config is never read or written."""

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("ATLS_CORP_JIRA_TOKEN", "fake-test-token")
    target = home / ".config" / "atlassian-skills" / "config.toml"
    monkeypatch.setattr("atlassian_skills.core.config.config_path", lambda: target)
    monkeypatch.setattr("atlassian_skills.cli.config.config_path", lambda: target)
    return target


def _invoke(*args: str) -> object:
    from atlassian_skills.cli.main import app

    return CliRunner().invoke(app, ["config", *args])


def _set_tty(monkeypatch: pytest.MonkeyPatch, value: bool) -> None:
    monkeypatch.setattr("atlassian_skills.cli.config._is_tty", lambda: value, raising=False)


class TestConfigSetKeys:
    def test_every_url_and_command_field_is_listed(self) -> None:
        fields = {name for name in Profile.model_fields if name.endswith(("_url", "_command"))}
        assert fields <= set(_SENSITIVE_PROFILE_FIELDS)

    @pytest.mark.parametrize(
        "key",
        ["profiles.corp.jira_ulr", "profiles.corp.token", "profiles.corp.auth.jiraa", "profiles.corp.auth", "colour"],
    )
    def test_unknown_key_is_refused(self, isolated_config: Path, monkeypatch: pytest.MonkeyPatch, key: str) -> None:
        _set_tty(monkeypatch, True)
        result = _invoke("set", key, "basic")

        assert result.exit_code == 1, result.output
        assert "Invalid config key" in result.output
        assert not isolated_config.exists()

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("default_profile", "corp"),
            ("attachment_writer", "compatible"),
            ("profiles.corp.auth.jira", "basic"),
            ("profiles.corp.auth.bamboo", "pat"),
        ],
    )
    def test_ordinary_key_is_set_without_a_terminal(
        self, isolated_config: Path, monkeypatch: pytest.MonkeyPatch, key: str, value: str
    ) -> None:
        _set_tty(monkeypatch, False)
        result = _invoke("set", key, value)

        assert result.exit_code == 0, result.output
        node: object = load_config(isolated_config).model_dump()
        for part in key.split("."):
            assert isinstance(node, dict)
            node = node[part]
        assert node == value

    @pytest.mark.parametrize("field", _SENSITIVE_PROFILE_FIELDS)
    def test_connection_and_credential_keys_need_a_terminal(
        self, isolated_config: Path, monkeypatch: pytest.MonkeyPatch, field: str
    ) -> None:
        save_config(Config(profiles={"corp": Profile(jira_url="https://jira.example.com")}), isolated_config)
        before = isolated_config.read_bytes()
        _set_tty(monkeypatch, False)

        result = _invoke("set", f"profiles.corp.{field}", _SENSITIVE_VALUES.get(field, "changed-value"))

        assert result.exit_code == 1, result.output
        assert "interactive terminal" in result.output
        # The refusal does not point an unattended caller at another way to make the change.
        assert str(isolated_config) not in result.output
        assert "edit" not in result.output
        assert isolated_config.read_bytes() == before

    @pytest.mark.parametrize("field", _SENSITIVE_PROFILE_FIELDS)
    def test_connection_and_credential_keys_are_set_from_a_terminal(
        self, isolated_config: Path, monkeypatch: pytest.MonkeyPatch, field: str
    ) -> None:
        _set_tty(monkeypatch, True)
        value = _SENSITIVE_VALUES.get(field, "changed-value")

        result = _invoke("set", f"profiles.corp.{field}", value)

        assert result.exit_code == 0, result.output
        assert getattr(load_config(isolated_config).profiles["corp"], field) == value


class TestConfigGetRedaction:
    @pytest.fixture
    def with_commands(self, isolated_config: Path) -> Path:
        profile = Profile(
            jira_url="https://jira.example.com",
            storage="command",
            credential_command="vault read shared-secret-path",
            jira_command="vault read jira-secret-path",
        )
        save_config(Config(profiles={"corp": profile}), isolated_config)
        return isolated_config

    @pytest.mark.parametrize("field", ["credential_command", "jira_command"])
    def test_a_command_value_is_redacted(self, with_commands: Path, field: str) -> None:
        result = _invoke("get", f"profiles.corp.{field}")

        assert result.exit_code == 0, result.output
        assert result.output.strip() == "configured (redacted)"

    @pytest.mark.parametrize("key", ["profiles.corp", "profiles"])
    def test_a_command_value_is_redacted_inside_a_section(self, with_commands: Path, key: str) -> None:
        result = _invoke("get", key)

        assert result.exit_code == 0, result.output
        assert "secret-path" not in result.output
        assert "configured (redacted)" in result.output
        assert "https://jira.example.com" in result.output

    @pytest.mark.parametrize("key", ["profiles.corp.jira_url", "profiles.corp", "profiles"])
    def test_userinfo_in_a_url_is_not_printed(self, isolated_config: Path, key: str) -> None:
        profile = Profile(jira_url="https://someone:hunter2@jira.example.com/ctx")
        save_config(Config(profiles={"corp": profile}), isolated_config)

        result = _invoke("get", key)

        assert result.exit_code == 0, result.output
        assert "hunter2" not in result.output
        assert "https://jira.example.com/ctx" in result.output

    def test_an_unset_command_and_other_values_print_as_before(self, with_commands: Path) -> None:
        assert _invoke("get", "profiles.corp.confluence_command").output.strip() == "None"
        assert _invoke("get", "profiles.corp.storage").output.strip() == "command"


class TestSaveConfigFile:
    def test_the_file_being_written_is_private_and_the_old_one_stays_whole(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import os

        import atlassian_skills.core.config as config_mod

        path = tmp_path / "config.toml"
        path.write_text('default_profile = "old"\n', encoding="utf-8")
        path.chmod(0o644)
        seen: dict[str, object] = {}
        real_dump = config_mod.tomli_w.dump

        def spying_dump(data: object, handle: object) -> None:
            seen["mode"] = os.fstat(handle.fileno()).st_mode & 0o777  # type: ignore[attr-defined]
            seen["target"] = path.read_text(encoding="utf-8")
            real_dump(data, handle)  # type: ignore[arg-type]

        monkeypatch.setattr(config_mod.tomli_w, "dump", spying_dump)
        save_config(Config(default_profile="new"), path)

        assert seen["target"] == 'default_profile = "old"\n'
        if os.name == "posix":  # Windows has no POSIX mode bits to check
            assert seen["mode"] == 0o600
            assert path.stat().st_mode & 0o777 == 0o600
        assert load_config(path).default_profile == "new"
        assert [p.name for p in tmp_path.iterdir()] == ["config.toml"]

    @pytest.fixture
    def home(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        home = tmp_path / "home"
        (home / ".config" / "atlassian-skills").mkdir(parents=True)
        (home / "dotfiles").mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))  # what Path.home() reads on Windows
        monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
        return home

    def test_a_link_to_a_file_inside_home_is_followed(self, home: Path) -> None:
        real = home / "dotfiles" / "config.toml"
        real.write_text('default_profile = "old"\n', encoding="utf-8")
        real.chmod(0o644)
        link = home / ".config" / "atlassian-skills" / "config.toml"
        link.symlink_to(real)

        save_config(Config(default_profile="new"), link)

        assert link.is_symlink()
        assert load_config(real).default_profile == "new"
        if os.name == "posix":
            assert real.stat().st_mode & 0o777 == 0o600
        assert [p.name for p in real.parent.iterdir()] == ["config.toml"]
        assert [p.name for p in link.parent.iterdir()] == ["config.toml"]

    def test_a_link_to_a_file_still_to_be_created_inside_home_is_followed(self, home: Path) -> None:
        real = home / "dotfiles" / "config.toml"
        link = home / ".config" / "atlassian-skills" / "config.toml"
        link.symlink_to(real)

        save_config(Config(default_profile="new"), link)

        assert link.is_symlink()
        assert load_config(real).default_profile == "new"
        if os.name == "posix":
            assert real.stat().st_mode & 0o777 == 0o600

    def test_a_link_outside_home_is_refused(self, home: Path, tmp_path: Path) -> None:
        real = tmp_path / "elsewhere.toml"
        real.write_text('default_profile = "kept"\n', encoding="utf-8")
        link = home / ".config" / "atlassian-skills" / "config.toml"
        link.symlink_to(real)

        with pytest.raises(AtlasError) as caught:
            save_config(Config(default_profile="new"), link)

        assert caught.value.code == "CONFIG_FILE_UNSAFE"
        assert "outside your home directory" in caught.value.message
        assert link.is_symlink()
        assert real.read_text(encoding="utf-8") == 'default_profile = "kept"\n'

    def test_a_link_to_something_other_than_a_file_is_refused(self, home: Path) -> None:
        link = home / ".config" / "atlassian-skills" / "config.toml"
        link.symlink_to(home / "dotfiles")

        with pytest.raises(AtlasError) as caught:
            save_config(Config(default_profile="new"), link)

        assert caught.value.code == "CONFIG_FILE_UNSAFE"
        assert "outside your home directory" not in caught.value.message
        assert "not an ordinary file" in caught.value.message
        assert (home / "dotfiles").is_dir()
        assert list((home / "dotfiles").iterdir()) == []


@pytest.mark.skipif(not hasattr(__import__("os"), "getuid"), reason="POSIX ownership and mode bits")
class TestLoadConfigCommandStorage:
    _COMMAND = '[profiles.corp]\nstorage = "command"\ncredential_command = "print-secret-marker"\n'

    def _write(self, tmp_path: Path, text: str, mode: int) -> Path:
        path = tmp_path / "config.toml"
        path.write_text(text, encoding="utf-8")
        path.chmod(mode)
        return path

    @pytest.mark.parametrize("mode", [0o620, 0o602, 0o666, 0o664])
    def test_command_storage_in_a_writable_file_is_refused(self, tmp_path: Path, mode: int) -> None:
        path = self._write(tmp_path, self._COMMAND, mode)

        with pytest.raises(AtlasError) as caught:
            load_config(path)

        assert caught.value.code == "CONFIG_FILE_UNSAFE"
        assert "print-secret-marker" not in caught.value.message
        assert str(path) in caught.value.message
        assert "writable by group or others" in caught.value.message

    def test_command_storage_in_a_file_owned_by_someone_else_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import os

        path = self._write(tmp_path, self._COMMAND, 0o600)
        other = os.getuid() + 1
        monkeypatch.setattr(os, "getuid", lambda: other)

        with pytest.raises(AtlasError):
            load_config(path)

    def test_the_checks_apply_to_the_file_a_link_names(self, tmp_path: Path) -> None:
        real = self._write(tmp_path, self._COMMAND, 0o664)
        link = tmp_path / "link.toml"
        link.symlink_to(real)

        with pytest.raises(AtlasError):
            load_config(link)

        real.chmod(0o600)
        assert load_config(link).profiles["corp"].storage == "command"

    def test_command_storage_in_a_private_file_loads(self, tmp_path: Path) -> None:
        path = self._write(tmp_path, self._COMMAND, 0o600)
        assert load_config(path).profiles["corp"].storage == "command"

    @pytest.mark.parametrize("storage", ["env", "keyring"])
    def test_other_storage_in_a_writable_file_still_loads(self, tmp_path: Path, storage: str) -> None:
        path = self._write(tmp_path, f'[profiles.corp]\nstorage = "{storage}"\n', 0o666)
        assert load_config(path).profiles["corp"].storage == storage
