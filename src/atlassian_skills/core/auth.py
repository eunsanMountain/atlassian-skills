from __future__ import annotations

import base64
import subprocess
from dataclasses import dataclass
from typing import Literal

from atlassian_skills.core.config import Profile, get_env_auth_method, get_env_token, get_env_user
from atlassian_skills.core.errors import AuthError


@dataclass
class Credential:
    method: Literal["pat", "basic"]
    token: str
    username: str | None = None

    def __repr__(self) -> str:
        """Redact the raw token in repr / debug output to avoid leaks via tracebacks / logs."""
        return f"Credential(method={self.method!r}, token=***redacted***, username={self.username!r})"

    __str__ = __repr__

    def to_header(self) -> dict[str, str]:
        """Return the Authorization header dict for this credential."""
        if self.method == "pat":
            return {"Authorization": f"Bearer {self.token}"}
        encoded = base64.b64encode(f"{self.username}:{self.token}".encode()).decode()
        return {"Authorization": f"Basic {encoded}"}


def _drop_line_end(value: str) -> str:
    """Remove one trailing line break: a Basic password may begin or end with other whitespace."""
    return value.removesuffix("\n").removesuffix("\r") if value.endswith("\n") else value


def _resolve_token_from_provider(
    profile_name: str, product: str, profile: Profile, method: Literal["pat", "basic"]
) -> str | None:
    """Resolve token via keyring or shell command, based on profile.storage."""
    if profile.storage == "keyring":
        try:
            import keyring
        except ImportError as exc:
            raise AuthError(
                f"storage='keyring' configured for profile '{profile_name}' but the keyring package "
                "could not be imported (it ships with atls by default — your install may be broken).",
                hint="Reinstall, e.g.: uv tool install --force 'atlassian-skills[keyring]' "
                "(pipx: pipx inject atlassian-skills keyring; pip: pip install 'atlassian-skills[keyring]')",
            ) from exc
        try:
            return keyring.get_password(f"atls-{profile_name}", f"{product}_token")
        except Exception as exc:  # noqa: BLE001 — keyring.errors.KeyringError (no backend / locked / init)
            # No usable backend / locked store (headless Linux without D-Bus, locked Keychain,
            # SSH/Docker/WSL). The only work here is the keyring lookup, so any failure means the
            # store is unreachable — surface it as AuthError so callers get a clean message + exit
            # code instead of a raw traceback. (Catching the base Exception rather than
            # keyring.errors.KeyringError avoids a second lazy import just to name the class.)
            raise AuthError(
                f"the OS keyring is unavailable or locked for profile '{profile_name}', product '{product}'.",
                hint="If this is a headless/SSH/Docker/WSL session the keyring often can't unlock — "
                "use environment variables instead (README → Manual setup), or unlock the keyring.",
            ) from exc

    if profile.storage == "command":
        # Per-product command wins over the shared credential_command.
        command = getattr(profile, f"{product}_command", None) or profile.credential_command
        if not command:
            raise AuthError(
                f"storage='command' configured for profile '{profile_name}' but no command is set "
                f"for product '{product}'.",
                hint=f'Add {product}_command = "<shell command>" (or a shared credential_command) to the profile.',
            )
        try:
            result = subprocess.run(
                command,
                shell=True,
                capture_output=True,
                text=True,
                timeout=5,
            )
        except subprocess.TimeoutExpired as exc:
            raise AuthError(
                f"credential command timed out for profile '{profile_name}', product '{product}'.",
                hint="Verify the configured credential provider in a secure terminal and ensure it completes promptly.",
            ) from exc
        if result.returncode != 0:
            raise AuthError(
                f"credential command exited {result.returncode} for profile '{profile_name}', product '{product}'.",
                hint="Run the configured credential provider manually in a secure terminal and verify its exit status.",
            )
        return (result.stdout.strip() if method == "pat" else _drop_line_end(result.stdout)) or None

    return None


def resolve_credential(
    profile_name: str,
    product: str,
    profile: Profile,
    *,
    cli_token: str | None = None,
    cli_user: str | None = None,
    cli_auth: str | None = None,
) -> Credential:
    """Resolve credentials with priority: CLI flags > env vars > provider (keyring/command).

    Args:
        profile_name: Profile name (e.g. "corp") — used to build env var names.
        product: Product name (e.g. "jira", "confluence") — used to build env var names.
        profile: The resolved Profile object from config.
        cli_token: Token provided via CLI flag (highest priority).
        cli_user: Username provided via CLI flag (highest priority).
        cli_auth: Auth method override via CLI flag ("pat" or "basic").

    Returns:
        A resolved Credential.

    Raises:
        AuthError: If token is missing or basic auth is missing a username.
    """
    env_auth = get_env_auth_method(profile_name, product)
    raw_method = cli_auth or env_auth or getattr(profile.auth, product, "pat")
    method: Literal["pat", "basic"] = "basic" if raw_method == "basic" else "pat"

    env_token = get_env_token(profile_name, product)
    if env_token and method == "basic":
        # A CRLF-terminated .env file leaves a line break; a Basic password may begin or end with a space.
        env_token = _drop_line_end(env_token)
    token = cli_token or env_token
    if token and method == "pat":
        # A CRLF-terminated .env file or `export TOKEN=$(cat file)` leaves surrounding whitespace.
        token = token.strip()

    if not token and profile.storage in ("keyring", "command"):
        token = _resolve_token_from_provider(profile_name, product, profile, method)

    if not token:
        env_key = f"ATLS_{profile_name.upper()}_{product.upper()}_TOKEN"
        raise AuthError(
            f"No token found for profile '{profile_name}', product '{product}'.",
            hint=f"export {env_key}=<your-token>",
        )

    if method == "basic":
        # A password may hold any character a header can carry; a line break or NUL
        # cannot be sent and usually means a warning line was captured with it. Not echoed.
        if any(character in "\r\n\x00" for character in token):
            raise AuthError(
                f"The password for profile '{profile_name}', product '{product}' contains a line break or NUL.",
                hint="Check that the password source prints only the password.",
            )
    elif any(character.isspace() or not character.isprintable() for character in token):
        # The value is never echoed: a credential command that printed a warning line
        # before the token would otherwise put the token into the error.
        raise AuthError(
            f"The token for profile '{profile_name}', product '{product}' contains whitespace or control characters.",
            hint="Check that the token source prints only the token (no warning lines, no embedded newline).",
        )

    # Determine username for basic auth: CLI flag > env var
    env_user = get_env_user(profile_name, product)
    username = cli_user or env_user

    if method == "basic" and not username:
        env_user_key = f"ATLS_{profile_name.upper()}_{product.upper()}_USER"
        raise AuthError(
            f"Basic auth requires a username for profile '{profile_name}', product '{product}'.",
            hint=f"export {env_user_key}=<your-username>",
        )

    return Credential(method=method, token=token, username=username)
