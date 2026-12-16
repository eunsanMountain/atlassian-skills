from __future__ import annotations

import os
import stat
import sys
import tempfile
from pathlib import Path
from typing import Literal

import tomli_w
from platformdirs import user_config_dir
from pydantic import BaseModel, ConfigDict

from atlassian_skills.core.errors import AtlasError

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib


class AuthConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    jira: Literal["pat", "basic"] = "pat"
    confluence: Literal["pat", "basic"] = "pat"
    bitbucket: Literal["pat", "basic"] = "pat"
    bamboo: Literal["pat", "basic"] = "basic"


class Profile(BaseModel):
    model_config = ConfigDict(frozen=False)

    jira_url: str | None = None
    confluence_url: str | None = None
    bitbucket_url: str | None = None
    bamboo_url: str | None = None
    auth: AuthConfig = AuthConfig()
    storage: Literal["env", "keyring", "plaintext", "command"] = "env"
    credential_command: str | None = None
    # Per-product command overrides for storage="command". When set, each takes
    # priority over the shared `credential_command` for that product — lets one
    # profile pull jira/confluence/bitbucket tokens from different vault entries.
    jira_command: str | None = None
    confluence_command: str | None = None
    bitbucket_command: str | None = None
    ca_bundle: str | None = None


class Config(BaseModel):
    model_config = ConfigDict(frozen=False)

    default_profile: str = "default"
    attachment_writer: Literal["native", "compatible"] = "native"
    profiles: dict[str, Profile] = {}


def config_path() -> Path:
    """Return the default config file path."""
    return Path(user_config_dir("atlassian-skills")) / "config.toml"


class UnsafeConfigFileError(AtlasError):
    """The config file is not one atls may trust or replace as it stands."""

    code = "CONFIG_FILE_UNSAFE"


def _refuse_command_storage_in_shared_file(target: Path, info: os.stat_result, config: Config) -> None:
    """`storage = "command"` runs a shell command from this file, so only its owner may write it.

    POSIX only: Windows has neither the mode bits nor `getuid`. Other storage modes keep
    loading, because nothing in them is executed.
    """

    if not hasattr(os, "getuid"):
        return
    if not any(profile.storage == "command" for profile in config.profiles.values()):
        return
    shared = info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
    if info.st_uid == os.getuid() and not shared:
        return
    raise UnsafeConfigFileError(
        f'Refusing storage = "command": {target} is '
        + ("writable by group or others" if shared else "owned by another user"),
        hint=f"Make it yours and private (chmod 600 {target}), or use another storage mode.",
        context={"reason": "config_file_writable_by_others" if shared else "config_file_not_owned"},
    )


def load_config(path: Path | None = None) -> Config:
    """Load config from TOML file. Returns empty Config if file does not exist."""
    target = path if path is not None else config_path()
    if not target.exists():
        return Config()
    with target.open("rb") as f:
        info = os.fstat(f.fileno())
        data = tomllib.load(f)
    config = Config.model_validate(data)
    _refuse_command_storage_in_shared_file(target, info, config)
    return config


def save_config(config: Config, path: Path | None = None) -> None:
    """Serialize config to TOML and replace the file with an owner-only copy.

    The new content goes to a 0600 temporary file in the same directory, which then
    replaces the target, so the file is never visible with a looser mode or half
    written. A symlinked config file is followed only to an ordinary file (or one still
    to be created) inside the home directory, which is how dotfile managers link it;
    the link itself stays. A link to anywhere else is refused.
    """
    target = path if path is not None else config_path()
    if target.is_symlink():
        resolved = target.resolve()
        outside_home = not resolved.is_relative_to(Path.home().resolve())
        if outside_home or (resolved.exists() and not resolved.is_file()):
            raise UnsafeConfigFileError(
                f"Refusing to write {target}: it is a link "
                + ("outside your home directory" if outside_home else "to something that is not an ordinary file"),
                hint="Edit the file the link points to directly.",
                context={"reason": "config_file_is_symlink"},
            )
        target = resolved
    target.parent.mkdir(parents=True, exist_ok=True)
    data = config.model_dump(exclude_none=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            tomli_w.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def get_profile(config: Config, name: str | None = None) -> Profile:
    """Return the named profile, or the default profile if name is None."""
    profile_name = name if name is not None else config.default_profile
    return config.profiles.get(profile_name, Profile())


# Legacy mcp-atlassian env var names (fallback)
_LEGACY_TOKEN_VARS: dict[str, str] = {
    "jira": "JIRA_PERSONAL_TOKEN",
    "confluence": "CONFLUENCE_PERSONAL_TOKEN",
    "bitbucket": "BITBUCKET_TOKEN",
}

_LEGACY_USER_VARS: dict[str, str] = {
    "bitbucket": "BITBUCKET_USERNAME",
}


def get_env_token(profile_name: str, product: str) -> str | None:
    """Read token from env. Priority: ATLS_{PROFILE}_{PRODUCT}_TOKEN > legacy vars."""
    # New format first
    key = f"ATLS_{profile_name.upper()}_{product.upper()}_TOKEN"
    val = os.environ.get(key)
    if val:
        return val
    # Legacy mcp-atlassian format
    legacy_key = _LEGACY_TOKEN_VARS.get(product.lower())
    if legacy_key:
        return os.environ.get(legacy_key)
    return None


def get_env_user(profile_name: str, product: str) -> str | None:
    """Read user from env. Priority: ATLS_{PROFILE}_{PRODUCT}_USER > legacy vars."""
    key = f"ATLS_{profile_name.upper()}_{product.upper()}_USER"
    val = os.environ.get(key)
    if val:
        return val
    legacy_key = _LEGACY_USER_VARS.get(product.lower())
    if legacy_key:
        return os.environ.get(legacy_key)
    return None


def get_env_auth_method(profile_name: str, product: str) -> str | None:
    """Read ATLS_{PROFILE}_{PRODUCT}_AUTH from environment."""
    key = f"ATLS_{profile_name.upper()}_{product.upper()}_AUTH"
    return os.environ.get(key)
