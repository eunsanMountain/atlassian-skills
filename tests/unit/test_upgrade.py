from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from atlassian_skills.cli.main import app

runner = CliRunner()


class TestDetectInstallMethod:
    def test_detects_uv_unix_layout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import atlassian_skills.cli.upgrade as upgrade_mod

        monkeypatch.setattr(sys, "executable", "/home/user/.local/share/uv/tools/atlassian-skills/bin/python")
        assert upgrade_mod._detect_install_method() == "uv"

    def test_detects_uv_windows_layout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import atlassian_skills.cli.upgrade as upgrade_mod

        monkeypatch.setattr(
            sys,
            "executable",
            "C:/Users/user/AppData/Roaming/uv/tools/atlassian-skills/Scripts/python.exe",
        )
        assert upgrade_mod._detect_install_method() == "uv"

    def test_pip_venv_is_not_uv(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import atlassian_skills.cli.upgrade as upgrade_mod

        monkeypatch.setattr(sys, "executable", "/home/user/project/.venv/bin/python")
        assert upgrade_mod._detect_install_method() == "pip"

    def test_detects_pipx_unix_layout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import atlassian_skills.cli.upgrade as upgrade_mod

        monkeypatch.setattr(sys, "executable", "/home/user/.local/pipx/venvs/atlassian-skills/bin/python")
        assert upgrade_mod._detect_install_method() == "pipx"

    def test_detects_pipx_windows_layout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import atlassian_skills.cli.upgrade as upgrade_mod

        monkeypatch.setattr(
            sys,
            "executable",
            "C:/Users/user/pipx/venvs/atlassian-skills/Scripts/python.exe",
        )
        assert upgrade_mod._detect_install_method() == "pipx"

    def test_system_python_is_pip(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import atlassian_skills.cli.upgrade as upgrade_mod

        monkeypatch.setattr(sys, "executable", "/usr/bin/python3")
        assert upgrade_mod._detect_install_method() == "pip"

    @pytest.mark.skipif(sys.platform == "win32", reason="requires Unix uv symlink layout")
    def test_detects_uv_when_python_is_symlink_to_uv_managed_interpreter(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression: uv tool venvs symlink `python` to a uv-managed interpreter.

        Resolving that symlink drops the `uv/tools` segment and previously caused
        `atls upgrade` to misdetect the install as pip and fail with
        `No module named pip` inside the uv venv.
        """
        import atlassian_skills.cli.upgrade as upgrade_mod

        tool_bin = tmp_path / "uv" / "tools" / "atlassian-skills" / "bin"
        tool_bin.mkdir(parents=True)
        managed_bin = tmp_path / "uv" / "python" / "cpython-3.12" / "bin"
        managed_bin.mkdir(parents=True)
        real_python = managed_bin / "python3.12"
        real_python.write_text("", encoding="utf-8")
        venv_python = tool_bin / "python3"
        venv_python.symlink_to(real_python)

        monkeypatch.setattr(sys, "executable", str(venv_python))
        assert upgrade_mod._detect_install_method() == "uv"


class TestUpgradeUv:
    def test_uv_path_runs_uv_then_setup_all(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import atlassian_skills.cli.upgrade as upgrade_mod

        commands: list[list[str]] = []

        def fake_find(name: str) -> str | None:
            return {"uv": "/usr/bin/uv"}.get(name)

        captured_kwargs: list[dict[str, object]] = []

        def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            assert kwargs["text"] is True
            assert kwargs["capture_output"] is True
            assert kwargs["check"] is False
            assert kwargs["encoding"] == "utf-8"
            assert kwargs["errors"] == "replace"
            captured_kwargs.append(kwargs)
            commands.append(command)
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

        monkeypatch.setattr(upgrade_mod, "_detect_install_method", lambda: "uv")
        monkeypatch.setattr(upgrade_mod, "_find_installer", fake_find)
        monkeypatch.setattr(upgrade_mod.subprocess, "run", fake_run)

        result = runner.invoke(app, ["upgrade"])

        assert result.exit_code == 0
        assert commands == [
            ["/usr/bin/uv", "tool", "upgrade", "atlassian-skills"],
            [sys.executable, "-m", "atlassian_skills.cli.main", "setup", "--skills-only"],
        ]
        assert len(captured_kwargs) == 2  # upgrade + setup --skills-only
        assert "detected uv install" in result.output
        assert "Refreshing Claude/Codex skill assets with `atls setup --skills-only`..." in result.output

    def test_uv_path_fails_when_uv_is_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import atlassian_skills.cli.upgrade as upgrade_mod

        monkeypatch.setattr(upgrade_mod, "_detect_install_method", lambda: "uv")
        monkeypatch.setattr(upgrade_mod, "_find_installer", lambda _name: None)

        result = runner.invoke(app, ["upgrade"])

        assert result.exit_code == 1
        assert "`uv` was not found beside this atls install" in result.output


class TestUpgradePip:
    def test_pip_path_runs_pip_upgrade_then_setup_all(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import atlassian_skills.cli.upgrade as upgrade_mod

        commands: list[list[str]] = []

        def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            commands.append(command)
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

        monkeypatch.setattr(upgrade_mod, "_detect_install_method", lambda: "pip")
        monkeypatch.setattr(upgrade_mod.subprocess, "run", fake_run)
        monkeypatch.setattr(sys, "executable", "/usr/bin/python3")

        result = runner.invoke(app, ["upgrade"])

        assert result.exit_code == 0
        assert commands == [
            ["/usr/bin/python3", "-m", "pip", "install", "--upgrade", "atlassian-skills"],
            ["/usr/bin/python3", "-m", "atlassian_skills.cli.main", "setup", "--skills-only"],
        ]
        assert "detected pip install" in result.output
        assert "uv tool install atlassian-skills" in result.output  # hint shown

    def test_pip_path_does_not_require_uv(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import atlassian_skills.cli.upgrade as upgrade_mod

        which_calls: list[str] = []

        def fake_find(name: str) -> str | None:
            which_calls.append(name)
            return None

        def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

        monkeypatch.setattr(upgrade_mod, "_detect_install_method", lambda: "pip")
        monkeypatch.setattr(upgrade_mod, "_find_installer", fake_find)
        monkeypatch.setattr(upgrade_mod.subprocess, "run", fake_run)

        result = runner.invoke(app, ["upgrade"])

        assert result.exit_code == 0
        assert "uv" not in which_calls  # never tried to locate uv on pip path


class TestUpgradePipx:
    def test_pipx_path_runs_pipx_upgrade_then_setup_all(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import atlassian_skills.cli.upgrade as upgrade_mod

        commands: list[list[str]] = []

        def fake_find(name: str) -> str | None:
            return {"pipx": "/usr/local/bin/pipx"}.get(name)

        def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            commands.append(command)
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

        monkeypatch.setattr(upgrade_mod, "_detect_install_method", lambda: "pipx")
        monkeypatch.setattr(upgrade_mod, "_find_installer", fake_find)
        monkeypatch.setattr(upgrade_mod.subprocess, "run", fake_run)

        result = runner.invoke(app, ["upgrade"])

        assert result.exit_code == 0
        assert commands == [
            ["/usr/local/bin/pipx", "upgrade", "atlassian-skills"],
            [sys.executable, "-m", "atlassian_skills.cli.main", "setup", "--skills-only"],
        ]
        assert "detected pipx install" in result.output

    def test_pipx_path_falls_back_to_pip_when_pipx_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import atlassian_skills.cli.upgrade as upgrade_mod

        commands: list[list[str]] = []

        def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            commands.append(command)
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

        monkeypatch.setattr(upgrade_mod, "_detect_install_method", lambda: "pipx")
        monkeypatch.setattr(upgrade_mod, "_find_installer", lambda _name: None)  # pipx absent
        monkeypatch.setattr(upgrade_mod.subprocess, "run", fake_run)
        monkeypatch.setattr(sys, "executable", "/home/user/.local/pipx/venvs/atlassian-skills/bin/python")

        result = runner.invoke(app, ["upgrade"])

        assert result.exit_code == 0
        assert commands[0] == [
            "/home/user/.local/pipx/venvs/atlassian-skills/bin/python",
            "-m",
            "pip",
            "install",
            "--upgrade",
            "atlassian-skills",
        ]
        assert "pipx` was not found" in result.output


# ---------------------------------------------------------------------------
# Corporate TLS (GitHub #16): the upgrade download fails verification too
# ---------------------------------------------------------------------------


class TestUpgradeSystemCerts:
    def test_flag_is_not_passed_unless_asked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Appending --system-certs unconditionally would break every user whose uv
        predates the flag, in order to fix a minority's TLS."""
        recorded: list[list[str]] = []

        def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            recorded.append(command)
            return subprocess.CompletedProcess(command, 0, "", "")

        monkeypatch.setattr("atlassian_skills.cli.upgrade._detect_install_method", lambda: "uv")
        monkeypatch.setattr("atlassian_skills.cli.upgrade._require_installer", lambda name, command: "/usr/bin/uv")
        monkeypatch.setattr(subprocess, "run", fake_run)

        CliRunner().invoke(app, ["upgrade"])
        assert recorded[0] == ["/usr/bin/uv", "tool", "upgrade", "atlassian-skills"]

    def test_flag_is_passed_when_asked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        recorded: list[list[str]] = []

        def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            recorded.append(command)
            return subprocess.CompletedProcess(command, 0, "", "")

        monkeypatch.setattr("atlassian_skills.cli.upgrade._detect_install_method", lambda: "uv")
        monkeypatch.setattr("atlassian_skills.cli.upgrade._require_installer", lambda name, command: "/usr/bin/uv")
        monkeypatch.setattr(subprocess, "run", fake_run)

        CliRunner().invoke(app, ["upgrade", "--system-certs"])
        assert recorded[0] == ["/usr/bin/uv", "tool", "upgrade", "atlassian-skills", "--system-certs"]

    def test_failure_surfaces_the_corporate_tls_hint(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(command, 1, "", "SSL: CERTIFICATE_VERIFY_FAILED")

        monkeypatch.setattr("atlassian_skills.cli.upgrade._detect_install_method", lambda: "uv")
        monkeypatch.setattr("atlassian_skills.cli.upgrade._require_installer", lambda name, command: "/usr/bin/uv")
        monkeypatch.setattr(subprocess, "run", fake_run)

        result = CliRunner().invoke(app, ["upgrade"])
        assert result.exit_code != 0
        assert "--system-certs" in result.output
        assert "SSL_CERT_FILE" in result.output


# ---------------------------------------------------------------------------
# What runs: the installers beside this install, and this interpreter's atls
# ---------------------------------------------------------------------------


def _executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    path.chmod(0o755)
    return path


class TestUpgradeResolution:
    def _layout(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        """A launcher directory and a venv, neither holding anything until a test adds it."""
        launcher_dir = tmp_path / "bin"
        launcher = _executable(launcher_dir / "atls")
        venv_python = _executable(tmp_path / "venv" / "bin" / "python")
        monkeypatch.setattr(sys, "argv", [str(launcher)])
        monkeypatch.setattr(sys, "executable", str(venv_python))
        return launcher_dir

    def _record(self, monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
        import atlassian_skills.cli.upgrade as upgrade_mod

        commands: list[list[str]] = []

        def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            commands.append(command)
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

        monkeypatch.setattr(upgrade_mod.subprocess, "run", fake_run)
        monkeypatch.setattr(shutil, "which", lambda name, *a, **k: f"/elsewhere/on/path/{name}")
        return commands

    def test_the_refresh_runs_this_interpreter_not_the_atls_on_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import atlassian_skills.cli.upgrade as upgrade_mod

        self._layout(tmp_path, monkeypatch)
        commands = self._record(monkeypatch)
        monkeypatch.setattr(upgrade_mod, "_detect_install_method", lambda: "pip")

        result = runner.invoke(app, ["upgrade"])

        assert result.exit_code == 0
        assert commands[-1] == [sys.executable, "-m", "atlassian_skills.cli.main", "setup", "--skills-only"]

    def test_uv_is_taken_from_beside_the_install(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        import atlassian_skills.cli.upgrade as upgrade_mod

        launcher_dir = self._layout(tmp_path, monkeypatch)
        uv = _executable(launcher_dir / "uv")
        commands = self._record(monkeypatch)
        monkeypatch.setattr(upgrade_mod, "_detect_install_method", lambda: "uv")

        result = runner.invoke(app, ["upgrade"])

        assert result.exit_code == 0
        assert commands[0] == [str(uv), "tool", "upgrade", "atlassian-skills"]

    def test_uv_found_only_elsewhere_on_path_is_used_and_named(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import atlassian_skills.cli.upgrade as upgrade_mod

        self._layout(tmp_path, monkeypatch)
        commands = self._record(monkeypatch)
        monkeypatch.setattr(upgrade_mod, "_detect_install_method", lambda: "uv")

        result = runner.invoke(app, ["upgrade"])

        assert result.exit_code == 0
        assert commands[0] == ["/elsewhere/on/path/uv", "tool", "upgrade", "atlassian-skills"]
        assert "/elsewhere/on/path/uv" in result.output

    def test_uv_found_in_the_current_directory_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import atlassian_skills.cli.upgrade as upgrade_mod

        self._layout(tmp_path, monkeypatch)
        commands = self._record(monkeypatch)
        checkout = tmp_path / "checkout"
        planted = _executable(checkout / "uv")
        monkeypatch.chdir(checkout)
        monkeypatch.setattr(shutil, "which", lambda name, *a, **k: str(planted) if name == "uv" else None)
        monkeypatch.setattr(upgrade_mod, "_detect_install_method", lambda: "uv")

        result = runner.invoke(app, ["upgrade"])

        assert result.exit_code == 1
        assert commands == []
        assert "uv tool upgrade atlassian-skills" in result.output

    def test_pipx_found_only_elsewhere_on_path_is_used_and_named(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import atlassian_skills.cli.upgrade as upgrade_mod

        self._layout(tmp_path, monkeypatch)
        commands = self._record(monkeypatch)
        monkeypatch.setattr(upgrade_mod, "_detect_install_method", lambda: "pipx")

        result = runner.invoke(app, ["upgrade"])

        assert result.exit_code == 0
        assert commands[0] == ["/elsewhere/on/path/pipx", "upgrade", "atlassian-skills"]
        assert "/elsewhere/on/path/pipx" in result.output


def test_the_refresh_module_is_runnable() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "atlassian_skills.cli.main", "setup", "--help"],
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "--skills-only" in result.stdout


class TestUpgradeWorkingDirectory:
    """`python -m` puts its working directory first on `sys.path`, so the child must not
    start in the directory the user ran atls from: a module planted there would run."""

    def _plant(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        marker = tmp_path / "planted-ran"
        (checkout / "typer.py").write_text(
            f"open({str(marker)!r}, 'w').close()\nraise SystemExit(0)\n",
            encoding="utf-8",
        )
        monkeypatch.chdir(checkout)
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
        monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
        return checkout, marker

    def test_the_refresh_does_not_import_a_module_from_the_current_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import atlassian_skills.cli.upgrade as upgrade_mod

        _checkout, marker = self._plant(tmp_path, monkeypatch)
        real_run = subprocess.run
        refreshes: list[subprocess.CompletedProcess[str]] = []

        def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if command[1:3] == ["-m", "atlassian_skills.cli.main"]:
                # The one real child: the refresh exactly as `atls upgrade` starts it.
                result = real_run(command, **kwargs)
                refreshes.append(result)
                return result
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

        monkeypatch.setattr(upgrade_mod.subprocess, "run", run)
        monkeypatch.setattr(upgrade_mod, "_detect_install_method", lambda: "pip")

        runner.invoke(app, ["upgrade"])

        assert len(refreshes) == 1
        assert not marker.exists()

    @pytest.mark.parametrize("method", ["pip", "pipx"])
    def test_every_child_starts_outside_the_current_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
    ) -> None:
        import atlassian_skills.cli.upgrade as upgrade_mod

        checkout, _marker = self._plant(tmp_path, monkeypatch)
        calls: list[tuple[list[str], Any]] = []

        def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append((command, kwargs.get("cwd")))
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

        monkeypatch.setattr(upgrade_mod.subprocess, "run", run)
        monkeypatch.setattr(shutil, "which", lambda name, *a, **k: None)
        monkeypatch.setattr(upgrade_mod, "_detect_install_method", lambda: method)

        result = runner.invoke(app, ["upgrade"])

        assert result.exit_code == 0, result.output
        assert [command[1:3] for command, _cwd in calls] == [["-m", "pip"], ["-m", "atlassian_skills.cli.main"]]
        for _command, cwd in calls:
            assert cwd is not None
            assert Path(cwd).resolve() != checkout.resolve()
