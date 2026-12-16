from __future__ import annotations

import typer
from pydantic import ValidationError as PydanticValidationError

from atlassian_skills.cli.setup import _is_tty
from atlassian_skills.core.config import AuthConfig, Config, Profile, config_path, load_config, save_config
from atlassian_skills.core.errors import strip_url_userinfo

config_app = typer.Typer(help="Manage atlassian-skills configuration", no_args_is_help=True)

#: Settable fields, read off the models so a new field is settable without a second list.
_TOP_LEVEL_KEYS = frozenset(Config.model_fields) - {"profiles"}
_PROFILE_KEYS = frozenset(Profile.model_fields) - {"auth"}
_AUTH_KEYS = frozenset(AuthConfig.model_fields)

_REDACTED = "configured (redacted)"


def _is_command_field(field: str) -> bool:
    return field.endswith("_command")


def _needs_terminal(field: str) -> bool:
    """Fields that decide where atls connects or how it obtains a credential."""
    return field.endswith("_url") or _is_command_field(field) or field in {"storage", "ca_bundle"}


@config_app.command("path")
def config_path_cmd() -> None:
    """Print the path to the configuration file."""
    typer.echo(str(config_path()))


@config_app.command("get")
def config_get(
    key: str = typer.Argument(..., help="Dot-separated config key, e.g. profiles.corp.jira_url"),
) -> None:
    """Print a specific configuration value."""
    config = load_config()
    data = config.model_dump()
    # Like `auth status`: a credential command can carry a secret path or the secret itself,
    # and a URL can carry `user:password@`.
    for profile in data["profiles"].values():
        for field, value in profile.items():
            if _is_command_field(field) and value is not None:
                profile[field] = _REDACTED
            elif field.endswith("_url") and isinstance(value, str):
                profile[field] = strip_url_userinfo(value)
    parts = key.split(".")
    node: object = data
    for part in parts:
        if not isinstance(node, dict) or part not in node:
            typer.echo(f"Key not found: {key}", err=True)
            raise typer.Exit(1)
        node = node[part]
    typer.echo(str(node))


def _validate_config_key(key: str) -> None:
    """Validate that the config key names a field the config models have."""
    if key in _TOP_LEVEL_KEYS:
        return
    parts = key.split(".")
    if len(parts) >= 3 and parts[0] == "profiles" and parts[1]:
        # profiles.<name>.<field> or profiles.<name>.auth.<product>
        if len(parts) == 3 and parts[2] in _PROFILE_KEYS:
            return
        if len(parts) == 4 and parts[2] == "auth" and parts[3] in _AUTH_KEYS:
            return
    raise typer.Exit(1)


@config_app.command("set")
def config_set(
    key: str = typer.Argument(..., help="Dot-separated config key, e.g. profiles.corp.jira_url"),
    value: str = typer.Argument(..., help="Value to set"),
) -> None:
    """Set a configuration value and save it to disk."""
    try:
        _validate_config_key(key)
    except typer.Exit:
        typer.echo(
            f"Invalid config key: {key!r}. Must be 'default_profile', 'attachment_writer', "
            "or 'profiles.<name>.<field>' with <field> one of: "
            + ", ".join([*sorted(_PROFILE_KEYS), *(f"auth.{product}" for product in sorted(_AUTH_KEYS))])
            + ".",
            err=True,
        )
        raise typer.Exit(1) from None
    field = key.split(".")[-1]
    if _needs_terminal(field) and not _is_tty():
        typer.echo(
            f"Refusing to set {key!r} from a non-interactive session: it decides where atls connects "
            "or how it obtains a credential.\n"
            "  Run this command yourself in an interactive terminal.",
            err=True,
        )
        raise typer.Exit(1)
    config = load_config()
    data = config.model_dump()
    parts = key.split(".")
    node = data
    for part in parts[:-1]:
        if not isinstance(node, dict):
            typer.echo(f"Key path invalid at segment '{part}'", err=True)
            raise typer.Exit(1)
        if part not in node:
            node[part] = {}
        node = node[part]
    if not isinstance(node, dict):
        typer.echo(f"Cannot set value at '{key}'", err=True)
        raise typer.Exit(1)
    node[parts[-1]] = value

    try:
        updated = Config.model_validate(data)
    except PydanticValidationError as exc:
        typer.echo(f"Invalid value for {key!r}: {exc.errors()[0]['msg']}", err=True)
        raise typer.Exit(1) from exc
    save_config(updated)
    typer.echo(f"Set {key} = {value}")
