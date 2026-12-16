from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Literal

import typer

PACKAGE_NAME = "atlassian-skills"


def _detect_install_method() -> Literal["uv", "pipx", "pip"]:
    """Return the tool that installed atls, based on `sys.executable` layout.

    - uv tool:  `<data>/uv/tools/<package>/(bin|Scripts)/python`
    - pipx:     `<data>/pipx/venvs/<package>/(bin|Scripts)/python`
    - pip:      anything else (system pip, pip inside a user-managed venv, ...)

    The check is case-insensitive and works identically on Windows, macOS, and Linux
    because `pathlib` normalises path separators before splitting into parts.

    We intentionally do **not** call `Path.resolve()` here: uv tool venvs symlink
    `python` to a uv-managed interpreter like `<data>/uv/python/cpython-.../bin/python`,
    and resolving the link would hide the `uv/tools` marker and misdetect the install
    as a plain pip venv.
    """
    parts = [p.lower() for p in Path(sys.executable).parts]
    for i in range(len(parts) - 1):
        if parts[i] == "uv" and parts[i + 1] == "tools":
            return "uv"
        if parts[i] == "pipx" and parts[i + 1] == "venvs":
            return "pipx"
    return "pip"


def _echo_process_output(result: subprocess.CompletedProcess[str]) -> None:
    if result.stdout:
        typer.echo(result.stdout.rstrip())
    if result.stderr:
        typer.echo(result.stderr.rstrip(), err=True)


_TLS_HINT = (
    "If you are on a corporate network with a TLS-inspecting proxy, the download itself can fail "
    "certificate verification. Retry with `atls upgrade --system-certs` (uv), or point "
    "SSL_CERT_FILE at your corporate CA bundle (PEM). For pip installs, `pip --cert <bundle>` "
    "is the equivalent."
)


def _child_cwd() -> str:
    """The working directory for every child: this install's prefix, not the user's.

    `python -m` puts its working directory first on `sys.path`, so a child started
    where the user ran atls would import a module planted there before the real one.
    `-I` would also drop user site-packages and break `pip --user` installs.
    """
    return sys.prefix


def _run_checked(command: list[str], *, step_name: str, tls_hint: bool = False) -> None:
    result = subprocess.run(
        command,
        cwd=_child_cwd(),
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )
    _echo_process_output(result)
    if result.returncode != 0:
        typer.echo(f"{step_name} failed with exit code {result.returncode}.", err=True)
        if tls_hint:
            typer.echo(f"Hint: {_TLS_HINT}", err=True)
        raise typer.Exit(result.returncode or 1)


def _install_dirs() -> list[Path]:
    """Where this install keeps its executables: the interpreter's and the launcher's.

    Not resolved: a uv tool launcher is a symlink into the tool venv, and the
    directory that holds `uv` is the one holding the link.
    """
    dirs = [Path(sys.executable).absolute().parent]
    launcher = Path(sys.argv[0]).expanduser() if sys.argv and sys.argv[0] else None
    if launcher is not None and launcher.parent != Path():
        dirs.append(launcher.absolute().parent)
    return list(dict.fromkeys(dirs))


def _find_installer(name: str) -> str | None:
    """`name` from this install's own directories, else from PATH with a notice.

    The install's directories are checked by hand rather than with
    `shutil.which(path=...)`, which on Windows also searches the current
    directory. The PATH fallback is announced so the user sees which program
    runs, and one found in the current directory is never used: a checkout can
    plant it there.
    """
    suffixes = (".exe", "") if sys.platform == "win32" else ("",)
    for directory in _install_dirs():
        for suffix in suffixes:
            candidate = directory / f"{name}{suffix}"
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
    found = shutil.which(name)
    if not found or Path(found).absolute().parent == Path.cwd().absolute():
        return None
    typer.echo(f"Using `{name}` found on PATH: {found}")
    return found


def _require_installer(name: str, command: str) -> str:
    path = _find_installer(name)
    if path:
        return path
    searched = ", ".join(str(directory) for directory in _install_dirs())
    typer.echo(
        f"`{name}` was not found beside this atls install ({searched}) or on PATH outside the current directory. "
        f"Run `{command}` yourself, then `atls setup --skills-only`.",
        err=True,
    )
    raise typer.Exit(1)


def upgrade(
    system_certs: bool = typer.Option(
        False,
        "--system-certs",
        help="Pass --system-certs to uv so the download trusts the OS certificate store (corporate TLS proxies).",
    ),
) -> None:
    """Upgrade the atls package (auto-detects uv/pipx/pip), then refresh assistant setup assets."""
    method = _detect_install_method()

    if method == "uv":
        uv = _require_installer("uv", f"uv tool upgrade {PACKAGE_NAME}")
        # --system-certs is opt-in on purpose: appending it unconditionally would
        # break every user whose uv predates the flag, to fix a minority's TLS.
        command = [uv, "tool", "upgrade", PACKAGE_NAME]
        if system_certs:
            command.append("--system-certs")
        typer.echo(f"Upgrading `{PACKAGE_NAME}` with `uv tool upgrade` (detected uv install)...")
        _run_checked(command, step_name="uv tool upgrade", tls_hint=True)
    elif method == "pipx":
        if system_certs:
            typer.echo("Note: --system-certs only applies to uv installs; set SSL_CERT_FILE for pipx/pip instead.")
        pipx = _find_installer("pipx")
        if pipx:
            typer.echo(f"Upgrading `{PACKAGE_NAME}` with `pipx upgrade` (detected pipx install)...")
            _run_checked([pipx, "upgrade", PACKAGE_NAME], step_name="pipx upgrade", tls_hint=True)
        else:
            typer.echo(
                "Detected a pipx install but `pipx` was not found — falling back to "
                "`pip install --upgrade` inside the pipx venv.",
            )
            _run_checked(
                [sys.executable, "-m", "pip", "install", "--upgrade", PACKAGE_NAME],
                step_name="pip install --upgrade",
                tls_hint=True,
            )
    else:
        typer.echo(f"Upgrading `{PACKAGE_NAME}` with `pip install --upgrade` (detected pip install)...")
        typer.echo(
            "Hint: consider reinstalling via `uv tool install atlassian-skills` or "
            "`pipx install atlassian-skills` for isolated, reproducible upgrades.",
        )
        _run_checked(
            [sys.executable, "-m", "pip", "install", "--upgrade", PACKAGE_NAME],
            step_name="pip install --upgrade",
            tls_hint=True,
        )

    typer.echo("Refreshing Claude/Codex skill assets with `atls setup --skills-only`...")
    # This interpreter, not an `atls` found on PATH: the upgraded package lives in its
    # site-packages, so `-m` loads the new `_assets/` even where a running `atls.exe`
    # could not be replaced.
    result = subprocess.run(
        [sys.executable, "-m", "atlassian_skills.cli.main", "setup", "--skills-only"],
        cwd=_child_cwd(),
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )
    _echo_process_output(result)
    if result.returncode != 0:
        typer.echo(f"atls setup --skills-only failed with exit code {result.returncode}.", err=True)
        raise typer.Exit(result.returncode or 1)
