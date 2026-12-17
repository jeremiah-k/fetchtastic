"""
Simplified automation configuration tests focused on coverage.
"""

import subprocess
from unittest.mock import ANY

import pytest

import fetchtastic.setup_config as setup_config


@pytest.mark.configuration
@pytest.mark.unit
class TestAutomationConfiguration:
    """Test automation configuration functionality."""

    def test_prompt_for_cron_frequency_valid_choices(self, mocker):
        """Test _prompt_for_cron_frequency with valid choices."""
        test_cases = [
            ("h", "hourly"),
            ("hourly", "hourly"),
            ("d", "daily"),
            ("daily", "daily"),
            ("n", "none"),
            ("none", "none"),
            ("", "hourly"),  # default
        ]

        for input_value, expected in test_cases:
            mocker.patch("builtins.input", return_value=input_value)
            result = setup_config._prompt_for_cron_frequency()
            assert result == expected

    def test_prompt_for_cron_frequency_invalid_choice(self, mocker):
        """Test _prompt_for_cron_frequency with invalid choice."""
        mocker.patch("builtins.input", side_effect=["invalid", "h"])

        result = setup_config._prompt_for_cron_frequency()
        assert result == "hourly"

    def test_configure_cron_job_with_frequency(self, mocker):
        """Test _configure_cron_job with valid frequency."""
        mock_setup = mocker.patch("fetchtastic.setup_config.setup_cron_job")
        mock_install = mocker.patch("fetchtastic.setup_config.install_crond")
        mocker.patch("builtins.input", return_value="daily")

        setup_config._configure_cron_job(install_crond_needed=True)

        mock_install.assert_called_once()
        mock_setup.assert_called_once_with("daily")

    def test_configure_cron_job_no_frequency(self, mocker):
        """Test _configure_cron_job when user selects none."""
        mock_setup = mocker.patch("fetchtastic.setup_config.setup_cron_job")
        mock_install = mocker.patch("fetchtastic.setup_config.install_crond")
        mocker.patch("builtins.input", return_value="none")

        setup_config._configure_cron_job(install_crond_needed=True)

        mock_install.assert_not_called()
        mock_setup.assert_not_called()

    def test_configure_cron_job_stops_when_termux_service_setup_fails(self, mocker):
        """Do not replace an existing schedule when the Termux scheduler cannot start."""
        mock_setup = mocker.patch("fetchtastic.setup_config.setup_cron_job")
        mock_remove = mocker.patch("fetchtastic.setup_config.remove_cron_job")
        mocker.patch("fetchtastic.setup_config.install_crond", return_value=False)
        mocker.patch("builtins.input", return_value="hourly")

        setup_config._configure_cron_job(
            install_crond_needed=True, remove_existing_on_none=True
        )

        mock_setup.assert_not_called()
        mock_remove.assert_not_called()

    def test_configure_cron_job_none_removes_existing_schedule(self, mocker):
        """Selecting none during reconfiguration intentionally removes the old job."""
        mock_setup = mocker.patch("fetchtastic.setup_config.setup_cron_job")
        mock_remove = mocker.patch("fetchtastic.setup_config.remove_cron_job")
        mock_install = mocker.patch("fetchtastic.setup_config.install_crond")
        mocker.patch("builtins.input", return_value="none")

        setup_config._configure_cron_job(
            install_crond_needed=True, remove_existing_on_none=True
        )

        mock_remove.assert_called_once_with()
        mock_install.assert_not_called()
        mock_setup.assert_not_called()

    def test_setup_boot_script_starts_services_and_uses_absolute_executable(
        self, mocker, tmp_path
    ):
        """Termux boot restarts services and invokes the resolved pipx shim."""
        boot_dir = tmp_path / ".termux" / "boot"
        executable = "/data/data/com.termux/files/home/.local/bin/fetchtastic"
        mocker.patch(
            "fetchtastic.setup_config.os.path.expanduser",
            return_value=str(boot_dir),
        )
        mocker.patch(
            "fetchtastic.setup_config._resolve_fetchtastic_executable",
            return_value=executable,
        )
        mocker.patch.dict(
            "fetchtastic.setup_config.os.environ",
            {"PREFIX": "/data/data/com.termux/files/usr"},
            clear=False,
        )

        setup_config.setup_boot_script()

        content = (boot_dir / "fetchtastic.sh").read_text(encoding="utf-8")
        assert (
            ". /data/data/com.termux/files/usr/etc/profile.d/start-services.sh"
            in content
        )
        assert f"{executable} download" in content

    def test_resolve_fetchtastic_executable_falls_back_to_pipx_bin(
        self, mocker, tmp_path
    ):
        """Automation resolves the default pipx shim even outside shell PATH."""
        pipx_bin = tmp_path / "pipx-bin"
        pipx_bin.mkdir()
        executable = pipx_bin / "fetchtastic"
        executable.write_text("#!/bin/sh\n", encoding="utf-8")
        executable.chmod(0o700)

        mocker.patch("fetchtastic.setup_config.shutil.which", return_value=None)
        mocker.patch.dict(
            "fetchtastic.setup_config.os.environ",
            {"PIPX_BIN_DIR": str(pipx_bin)},
            clear=False,
        )

        assert setup_config._resolve_fetchtastic_executable() == str(executable)

    def test_setup_reboot_cron_job_quotes_executable_path(self, mocker):
        """The reboot entry shell-quotes resolved executable paths containing spaces."""
        mocker.patch("fetchtastic.setup_config.platform.system", return_value="Linux")
        mocker.patch("fetchtastic.setup_config._crontab_available", return_value=True)
        mocker.patch(
            "fetchtastic.setup_config.shutil.which", return_value="/usr/bin/crontab"
        )
        mocker.patch(
            "fetchtastic.setup_config._resolve_fetchtastic_executable",
            return_value="/home/user/My Apps/fetchtastic",
        )
        mocker.patch(
            "fetchtastic.setup_config.subprocess.run",
            return_value=mocker.MagicMock(returncode=0, stdout=""),
        )
        process = mocker.MagicMock(returncode=0)
        mocker.patch("fetchtastic.setup_config.subprocess.Popen", return_value=process)

        setup_config.setup_reboot_cron_job()

        written = process.communicate.call_args.kwargs["input"]
        assert (
            "@reboot '/home/user/My Apps/fetchtastic' download  # fetchtastic"
            in written
        )

    def test_crontab_available_false_when_missing(self, mocker, capsys):
        mocker.patch("fetchtastic.setup_config.shutil.which", return_value=None)
        assert setup_config._crontab_available() is False
        # Function is now pure and doesn't print
        assert capsys.readouterr().out == ""

    def test_setup_cron_job_reports_crontab_install_failure(self, mocker):
        """A rejected crontab update must not be reported as successfully added."""
        mocker.patch("fetchtastic.setup_config.platform.system", return_value="Linux")
        mocker.patch("fetchtastic.setup_config._crontab_available", return_value=True)
        mocker.patch(
            "fetchtastic.setup_config.shutil.which", return_value="/usr/bin/crontab"
        )
        mocker.patch(
            "fetchtastic.setup_config._resolve_fetchtastic_executable",
            return_value="/home/user/.local/bin/fetchtastic",
        )
        mocker.patch(
            "fetchtastic.setup_config.subprocess.run",
            return_value=mocker.MagicMock(returncode=0, stdout=""),
        )
        process = mocker.MagicMock(returncode=1)
        mocker.patch("fetchtastic.setup_config.subprocess.Popen", return_value=process)
        mock_error = mocker.patch("fetchtastic.setup_config.logger.error")

        setup_config.setup_cron_job("hourly")

        mock_error.assert_called_once_with(
            "Failed to install cron job: crontab exited with status %s", 1
        )

    def test_setup_cron_job_returns_early_without_crontab(self, mocker):
        mocker.patch("fetchtastic.setup_config.platform.system", return_value="Linux")
        mocker.patch("fetchtastic.setup_config._crontab_available", return_value=False)
        mock_run = mocker.patch("fetchtastic.setup_config.subprocess.run")
        setup_config.setup_cron_job("hourly")
        mock_run.assert_not_called()

    def test_check_cron_job_exists_returns_false_without_crontab(self, mocker):
        mocker.patch("fetchtastic.setup_config.platform.system", return_value="Linux")
        mocker.patch("fetchtastic.setup_config._crontab_available", return_value=False)
        mock_run = mocker.patch("fetchtastic.setup_config.subprocess.run")
        assert setup_config.check_cron_job_exists() is False
        mock_run.assert_not_called()

    def test_check_any_cron_jobs_exist_returns_false_without_crontab(self, mocker):
        mocker.patch("fetchtastic.setup_config.platform.system", return_value="Linux")
        mocker.patch("fetchtastic.setup_config._crontab_available", return_value=False)
        mock_run = mocker.patch("fetchtastic.setup_config.subprocess.run")
        assert setup_config.check_any_cron_jobs_exist() is False
        mock_run.assert_not_called()

    def test_setup_automation_skips_cron_when_crontab_missing(self, mocker):
        mocker.patch("fetchtastic.setup_config.platform.system", return_value="Linux")
        mocker.patch("fetchtastic.setup_config.is_termux", return_value=False)
        mocker.patch("fetchtastic.setup_config._crontab_available", return_value=False)
        mocker.patch(
            "fetchtastic.setup_config.check_any_cron_jobs_exist",
            side_effect=AssertionError("Should not query cron without crontab"),
        )

        config = {}

        def wants(_section: str) -> bool:
            """
            Indicates that every setup section should be executed.

            Parameters:
                _section (str): Name of the setup section (ignored).

            Returns:
                True if the section should run, False otherwise.
            """
            return True

        assert (
            setup_config._setup_automation(config, is_partial_run=False, wants=wants)
            == {}
        )

    def test_setup_notifications_enable_new(self, mocker):
        """Test _setup_notifications enabling notifications."""
        config = {}

        # Mock simple input sequence to avoid infinite loops
        mocker.patch(
            "builtins.input",
            side_effect=["y", "custom.server.com", "test-topic", "n", "y"],
        )
        mocker.patch(
            "fetchtastic.setup_config.copy_to_clipboard_func", return_value=True
        )

        result = setup_config._setup_notifications(config)

        assert result["NTFY_TOPIC"] == "test-topic"
        assert result["NTFY_SERVER"] == "https://custom.server.com"

    def test_setup_notifications_disable(self, mocker):
        """Test _setup_notifications disabling notifications."""
        config = {
            "NTFY_TOPIC": "existing-topic",
            "NTFY_SERVER": "https://existing.server.com",
            "NOTIFY_ON_DOWNLOAD_ONLY": True,
        }

        mocker.patch("builtins.input", side_effect=["n", "y"])

        result = setup_config._setup_notifications(config)

        assert result["NTFY_TOPIC"] == ""
        assert result["NTFY_SERVER"] == ""

    def test_setup_github_token_valid(self, mocker):
        """Test _setup_github with valid token."""
        config = {}

        mocker.patch("builtins.input", side_effect=["y", "ghp_test_token_1234567890"])
        mocker.patch("getpass.getpass", return_value="ghp_test_token_1234567890")

        result = setup_config._setup_github(config)

        assert result["GITHUB_TOKEN"] == "ghp_test_token_1234567890"

    def test_setup_github_token_invalid(self, mocker):
        """Test _setup_github with invalid token format."""
        config = {}

        mocker.patch("builtins.input", side_effect=["y", "invalid_token"])
        mocker.patch("getpass.getpass", return_value="invalid_token")

        result = setup_config._setup_github(config)

        assert "GITHUB_TOKEN" not in result

    def test_setup_github_keep_existing(self, mocker):
        """Test _setup_github keeping existing token."""
        config = {"GITHUB_TOKEN": "ghp_existing_token_1234567890"}

        mocker.patch("builtins.input", return_value="n")  # Don't change

        result = setup_config._setup_github(config)

        assert result["GITHUB_TOKEN"] == "ghp_existing_token_1234567890"

    def test_prompt_for_setup_sections_full_setup(self, mocker):
        """Test _prompt_for_setup_sections for full setup."""
        mocker.patch("builtins.input", return_value="")

        result = setup_config._prompt_for_setup_sections()
        assert result is None  # Indicates full setup

    def test_prompt_for_setup_sections_partial(self, mocker):
        """Test _prompt_for_setup_sections for partial selection."""
        mocker.patch("builtins.input", return_value="a,f")

        result = setup_config._prompt_for_setup_sections()
        assert result == {"app", "firmware"}


@pytest.mark.parametrize("install", ["setup_cron_job", "setup_reboot_cron_job"])
@pytest.mark.parametrize(
    "stderr, expected_write",
    [
        ("permission denied", False),
        ("no crontab for user", True),
        ("crontab: no crontab for user", True),
    ],
)
def test_crontab_replacement_requires_readable_or_confirmed_empty_table(
    mocker, install, stderr, expected_write
):
    mocker.patch("fetchtastic.setup_config.platform.system", return_value="Linux")
    mocker.patch(
        "fetchtastic.setup_config.shutil.which", return_value="/usr/bin/crontab"
    )
    mocker.patch(
        "fetchtastic.setup_config._resolve_fetchtastic_executable",
        return_value="/usr/bin/fetchtastic",
    )
    mocker.patch(
        "fetchtastic.setup_config.subprocess.run",
        return_value=mocker.MagicMock(returncode=1, stdout="", stderr=stderr),
    )
    write = mocker.patch(
        "fetchtastic.setup_config.subprocess.Popen",
        return_value=mocker.MagicMock(returncode=0),
    )
    getattr(setup_config, install)()
    assert write.called is expected_write


def test_failed_boot_script_replacement_preserves_existing_script(mocker, tmp_path):
    boot = tmp_path / "fetchtastic.sh"
    boot.write_text("previous script", encoding="utf-8")
    mocker.patch(
        "fetchtastic.setup_config.os.path.expanduser", return_value=str(tmp_path)
    )
    mocker.patch(
        "fetchtastic.setup_config._resolve_fetchtastic_executable",
        return_value="/usr/bin/fetchtastic",
    )
    mocker.patch(
        "fetchtastic.setup_config.os.replace", side_effect=OSError("replacement failed")
    )
    setup_config.setup_boot_script()
    assert boot.read_text(encoding="utf-8") == "previous script"
    assert list(tmp_path.iterdir()) == [boot]


@pytest.mark.parametrize("install", ["remove_cron_job", "remove_reboot_cron_job"])
def test_crontab_removal_refuses_failed_read(mocker, install):
    mocker.patch("fetchtastic.setup_config.platform.system", return_value="Linux")
    mocker.patch("fetchtastic.setup_config._crontab_available", return_value=True)
    mocker.patch(
        "fetchtastic.setup_config.shutil.which", return_value="/usr/bin/crontab"
    )
    mocker.patch(
        "fetchtastic.setup_config.subprocess.run",
        return_value=mocker.MagicMock(
            returncode=2, stdout="", stderr="permission denied"
        ),
    )
    write = mocker.patch("fetchtastic.setup_config.subprocess.Popen")
    error = mocker.patch("fetchtastic.setup_config.logger.error")

    assert getattr(setup_config, install)() is False
    write.assert_not_called()
    error.assert_called_once_with(
        "Could not read current crontab; leaving it unchanged"
    )


@pytest.mark.parametrize(
    "install, expected_error",
    [
        ("remove_cron_job", "Failed to remove cron job"),
        ("remove_reboot_cron_job", "Failed to remove reboot cron job"),
    ],
)
def test_crontab_removal_reports_write_failure(mocker, capsys, install, expected_error):
    mocker.patch("fetchtastic.setup_config.platform.system", return_value="Linux")
    mocker.patch("fetchtastic.setup_config._crontab_available", return_value=True)
    mocker.patch(
        "fetchtastic.setup_config.shutil.which", return_value="/usr/bin/crontab"
    )
    mocker.patch(
        "fetchtastic.setup_config.subprocess.run",
        return_value=mocker.MagicMock(
            returncode=0,
            stdout="0 * * * * /usr/bin/fetchtastic download  # fetchtastic\n",
        ),
    )
    mocker.patch(
        "fetchtastic.setup_config.subprocess.Popen",
        return_value=mocker.MagicMock(returncode=1),
    )
    error = mocker.patch("fetchtastic.setup_config.logger.error")

    assert getattr(setup_config, install)() is False
    assert error.call_args.args[0].startswith(expected_error)
    assert "removed." not in capsys.readouterr().out


def test_configure_cron_job_does_not_claim_removal_on_failure(mocker, capsys):
    mocker.patch("builtins.input", return_value="none")
    mocker.patch("fetchtastic.setup_config.remove_cron_job", return_value=False)

    setup_config._configure_cron_job(
        install_crond_needed=True, remove_existing_on_none=True
    )

    out = capsys.readouterr().out
    assert "Existing cron job removed." not in out
    assert "Cron job has not been set up." in out


def test_crontab_write_timeout_kills_child(mocker):
    mocker.patch("fetchtastic.setup_config.platform.system", return_value="Linux")
    mocker.patch("fetchtastic.setup_config._crontab_available", return_value=True)
    mocker.patch(
        "fetchtastic.setup_config.shutil.which", return_value="/usr/bin/crontab"
    )
    mocker.patch(
        "fetchtastic.setup_config._resolve_fetchtastic_executable",
        return_value="/usr/bin/fetchtastic",
    )
    mocker.patch(
        "fetchtastic.setup_config.subprocess.run",
        return_value=mocker.MagicMock(returncode=0, stdout=""),
    )
    process = mocker.MagicMock()
    process.communicate.side_effect = subprocess.TimeoutExpired("crontab", 30)
    mocker.patch("fetchtastic.setup_config.subprocess.Popen", return_value=process)
    error = mocker.patch("fetchtastic.setup_config.logger.error")

    setup_config.setup_cron_job("hourly")

    process.kill.assert_called_once()
    process.wait.assert_called_once_with(timeout=5)
    error.assert_called_once_with("Timed out updating crontab")


def test_setup_boot_script_handles_directory_creation_failure(mocker, tmp_path):
    boot_dir = tmp_path / ".termux" / "boot"
    mocker.patch(
        "fetchtastic.setup_config.os.path.expanduser", return_value=str(boot_dir)
    )
    mocker.patch(
        "fetchtastic.setup_config._resolve_fetchtastic_executable",
        return_value="/usr/bin/fetchtastic",
    )
    mocker.patch("fetchtastic.setup_config.os.path.exists", return_value=False)
    mocker.patch(
        "fetchtastic.setup_config.os.makedirs",
        side_effect=OSError("permission denied"),
    )
    error = mocker.patch("fetchtastic.setup_config.logger.error")

    setup_config.setup_boot_script()

    error.assert_called_once_with("Could not install Termux boot script: %s", ANY)
