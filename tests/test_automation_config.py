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

    def test_setup_automation_skips_cron_when_crontab_missing(self, mocker, capsys):
        mocker.patch("fetchtastic.setup_config.platform.system", return_value="Linux")
        mocker.patch("fetchtastic.setup_config.is_termux", return_value=False)
        mocker.patch("fetchtastic.setup_config._crontab_available", return_value=False)
        mock_run = mocker.patch("fetchtastic.setup_config.subprocess.run")
        mock_input = mocker.patch("builtins.input")
        mock_input.side_effect = AssertionError("No prompts expected without crontab")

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
        mock_run.assert_not_called()
        assert (
            "Cron configuration skipped: 'crontab' command not found on this system."
            in capsys.readouterr().out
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


@pytest.mark.parametrize(
    ("returncode", "stderr"),
    [(0, ""), (1, "no crontab for user")],
)
def test_setup_automation_linux_empty_and_bsd_empty_tables_use_fresh_path(
    mocker, returncode, stderr
):
    """Exit-0 empty tables and BSD 'no crontab for' listings both prompt fresh."""
    mocker.patch("fetchtastic.setup_config.platform.system", return_value="Linux")
    mocker.patch("fetchtastic.setup_config.is_termux", return_value=False)
    mocker.patch("fetchtastic.setup_config._crontab_available", return_value=True)
    mocker.patch(
        "fetchtastic.setup_config.shutil.which", return_value="/usr/bin/crontab"
    )
    mocker.patch(
        "fetchtastic.setup_config.subprocess.run",
        return_value=mocker.MagicMock(returncode=returncode, stdout="", stderr=stderr),
    )
    mock_input = mocker.patch("builtins.input")
    mock_input.side_effect = ["h", "n"]  # hourly cron, no reboot cron
    mock_setup_cron = mocker.patch("fetchtastic.setup_config.setup_cron_job")
    mock_popen = mocker.patch("fetchtastic.setup_config.subprocess.Popen")

    setup_config._setup_automation({}, False, lambda _: True)

    mock_setup_cron.assert_called_once_with("hourly")
    mock_popen.assert_not_called()


def test_setup_automation_linux_empty_table_still_asks_startup_prompt(mocker, capsys):
    """Empty tables keep the fresh prompts, including the startup question."""
    mocker.patch("fetchtastic.setup_config.platform.system", return_value="Linux")
    mocker.patch("fetchtastic.setup_config.is_termux", return_value=False)
    mocker.patch("fetchtastic.setup_config._crontab_available", return_value=True)
    mocker.patch(
        "fetchtastic.setup_config.shutil.which", return_value="/usr/bin/crontab"
    )
    mocker.patch(
        "fetchtastic.setup_config.subprocess.run",
        return_value=mocker.MagicMock(returncode=0, stdout=""),
    )
    mock_input = mocker.patch("builtins.input")
    mock_input.side_effect = ["h", "n"]  # hourly cron, no reboot cron
    mock_setup_cron = mocker.patch("fetchtastic.setup_config.setup_cron_job")
    mock_setup_reboot = mocker.patch("fetchtastic.setup_config.setup_reboot_cron_job")
    mock_popen = mocker.patch("fetchtastic.setup_config.subprocess.Popen")

    setup_config._setup_automation({}, False, lambda _: True)

    prompts = [call.args[0] for call in mock_input.call_args_list]
    assert len(prompts) == 2
    assert prompts[0].startswith("How often should Fetchtastic check for updates?")
    assert prompts[1].startswith("Do you want Fetchtastic to run on system startup?")
    assert "Reboot cron job has not been set up." in capsys.readouterr().out
    mock_setup_cron.assert_called_once_with("hourly")
    mock_setup_reboot.assert_not_called()
    mock_popen.assert_not_called()


def test_setup_automation_linux_mixed_crontab_single_snapshot_precedence(
    mocker, capsys
):
    """Mixed tables take one snapshot; Fetchtastic entries win the prompt path."""
    mocker.patch("fetchtastic.setup_config.platform.system", return_value="Linux")
    mocker.patch("fetchtastic.setup_config.is_termux", return_value=False)
    mocker.patch("fetchtastic.setup_config._crontab_available", return_value=True)
    mocker.patch(
        "fetchtastic.setup_config.shutil.which", return_value="/usr/bin/crontab"
    )
    mock_run = mocker.patch(
        "fetchtastic.setup_config.subprocess.run",
        return_value=mocker.MagicMock(
            returncode=0,
            stdout=(
                "*/5 * * * * /usr/bin/backup run\n"
                "0 * * * * /usr/bin/fetchtastic download  # fetchtastic\n"
            ),
        ),
    )
    mock_input = mocker.patch("builtins.input")
    mock_input.side_effect = ["n"]  # decline reconfigure
    mock_popen = mocker.patch("fetchtastic.setup_config.subprocess.Popen")
    mock_setup_reboot = mocker.patch("fetchtastic.setup_config.setup_reboot_cron_job")

    setup_config._setup_automation({}, False, lambda _: True)

    prompt = mock_input.call_args_list[0].args[0]
    assert prompt.startswith("Fetchtastic cron jobs are already set up")
    assert mock_run.call_count == 1
    assert "Cron job configurations left unchanged." in capsys.readouterr().out
    mock_popen.assert_not_called()
    mock_setup_reboot.assert_not_called()


def test_setup_automation_linux_other_entries_prompt_no_claim(mocker, capsys):
    """Unrelated-only tables are offered a cron job without claiming one exists."""
    mocker.patch("fetchtastic.setup_config.platform.system", return_value="Linux")
    mocker.patch("fetchtastic.setup_config.is_termux", return_value=False)
    mocker.patch("fetchtastic.setup_config._crontab_available", return_value=True)
    mocker.patch(
        "fetchtastic.setup_config.shutil.which", return_value="/usr/bin/crontab"
    )
    mocker.patch(
        "fetchtastic.setup_config.subprocess.run",
        return_value=mocker.MagicMock(
            returncode=0, stdout="*/15 * * * * /usr/bin/rsync -a\n"
        ),
    )
    mock_input = mocker.patch("builtins.input")
    mock_input.side_effect = ["n"]  # decline cron config; startup is never asked
    mock_popen = mocker.patch("fetchtastic.setup_config.subprocess.Popen")
    mock_setup_cron = mocker.patch("fetchtastic.setup_config.setup_cron_job")
    mock_setup_reboot = mocker.patch("fetchtastic.setup_config.setup_reboot_cron_job")

    setup_config._setup_automation({}, False, lambda _: True)

    prompt = mock_input.call_args_list[0].args[0]
    assert "Existing cron entries were found" in prompt
    assert "Fetchtastic cron jobs are already set up" not in prompt
    assert len(mock_input.call_args_list) == 1
    assert "Cron job configuration left unchanged." in capsys.readouterr().out
    mock_setup_cron.assert_not_called()
    mock_setup_reboot.assert_not_called()
    mock_popen.assert_not_called()


def test_setup_automation_linux_boot_only_table_declined_startup_removes_entry(
    mocker, capsys
):
    """Declining startup on a boot-only Fetchtastic table still removes the entry."""
    mocker.patch("fetchtastic.setup_config.platform.system", return_value="Linux")
    mocker.patch("fetchtastic.setup_config.is_termux", return_value=False)
    mocker.patch("fetchtastic.setup_config._crontab_available", return_value=True)
    mocker.patch(
        "fetchtastic.setup_config.shutil.which", return_value="/usr/bin/crontab"
    )
    mocker.patch(
        "fetchtastic.setup_config.subprocess.run",
        return_value=mocker.MagicMock(
            returncode=0,
            stdout="@reboot /usr/bin/fetchtastic download  # fetchtastic\n",
        ),
    )
    mock_input = mocker.patch("builtins.input")
    mock_input.side_effect = ["n", "n"]  # decline cron config, decline startup
    mock_popen = mocker.patch(
        "fetchtastic.setup_config.subprocess.Popen",
        return_value=mocker.MagicMock(returncode=0),
    )
    mock_setup_cron = mocker.patch("fetchtastic.setup_config.setup_cron_job")
    mock_setup_reboot = mocker.patch("fetchtastic.setup_config.setup_reboot_cron_job")

    setup_config._setup_automation({}, False, lambda _: True)

    prompt = mock_input.call_args_list[0].args[0]
    assert "Existing cron entries were found" in prompt
    assert "Reboot cron job will not be set up." in capsys.readouterr().out
    assert mock_popen.call_count == 1  # the removal rewrite
    written = mock_popen.return_value.communicate.call_args.kwargs["input"]
    assert "fetchtastic" not in written
    mock_setup_cron.assert_not_called()
    mock_setup_reboot.assert_not_called()


def test_setup_automation_linux_other_entries_declined_skips_startup_prompt(
    mocker, capsys
):
    """Declining the cron offer on unrelated tables skips startup entirely."""
    mocker.patch("fetchtastic.setup_config.platform.system", return_value="Linux")
    mocker.patch("fetchtastic.setup_config.is_termux", return_value=False)
    mocker.patch("fetchtastic.setup_config._crontab_available", return_value=True)
    mocker.patch(
        "fetchtastic.setup_config.shutil.which", return_value="/usr/bin/crontab"
    )
    mocker.patch(
        "fetchtastic.setup_config.subprocess.run",
        return_value=mocker.MagicMock(
            returncode=0, stdout="*/15 * * * * /usr/bin/rsync -a\n"
        ),
    )
    mock_input = mocker.patch("builtins.input")
    mock_input.side_effect = ["n"]  # decline cron config; startup is never asked
    mock_popen = mocker.patch("fetchtastic.setup_config.subprocess.Popen")
    mock_setup_cron = mocker.patch("fetchtastic.setup_config.setup_cron_job")
    mock_setup_reboot = mocker.patch("fetchtastic.setup_config.setup_reboot_cron_job")

    setup_config._setup_automation({}, False, lambda _: True)

    prompts = [call.args[0] for call in mock_input.call_args_list]
    assert len(prompts) == 1
    assert prompts[0].startswith("Existing cron entries were found")
    assert not any("system startup" in prompt for prompt in prompts)
    assert "Cron job configuration left unchanged." in capsys.readouterr().out
    mock_setup_cron.assert_not_called()
    mock_setup_reboot.assert_not_called()
    mock_popen.assert_not_called()


def test_setup_automation_termux_other_entries_fresh_path(mocker, capsys):
    """Termux unrelated-only tables keep the fresh frequency/install/boot flow."""
    mocker.patch("fetchtastic.setup_config.platform.system", return_value="Linux")
    mocker.patch("fetchtastic.setup_config.is_termux", return_value=True)
    mocker.patch("fetchtastic.setup_config._crontab_available", return_value=True)
    mocker.patch(
        "fetchtastic.setup_config.shutil.which", return_value="/usr/bin/crontab"
    )
    mocker.patch(
        "fetchtastic.setup_config.subprocess.run",
        return_value=mocker.MagicMock(
            returncode=0, stdout="*/15 * * * * /usr/bin/rsync -a\n"
        ),
    )
    mocker.patch(
        "fetchtastic.setup_config.check_boot_script_exists", return_value=False
    )
    mock_input = mocker.patch("builtins.input")
    mock_input.side_effect = ["h", "y"]  # hourly cron, boot script
    mock_install_crond = mocker.patch("fetchtastic.setup_config.install_crond")
    mock_setup_cron = mocker.patch("fetchtastic.setup_config.setup_cron_job")
    mock_setup_boot = mocker.patch("fetchtastic.setup_config.setup_boot_script")

    setup_config._setup_automation({}, False, lambda _: True)

    mock_install_crond.assert_called_once()
    mock_setup_cron.assert_called_once_with("hourly")
    mock_setup_boot.assert_called_once()
    assert "already set up" not in capsys.readouterr().out


@pytest.mark.parametrize("failure", ["exit_2", "timeout", "os_error"])
def test_setup_automation_linux_unreadable_reads_skip_schedule(mocker, capsys, failure):
    """A failed crontab read skips schedule prompts and mutations."""
    mocker.patch("fetchtastic.setup_config.platform.system", return_value="Linux")
    mocker.patch("fetchtastic.setup_config.is_termux", return_value=False)
    mocker.patch("fetchtastic.setup_config._crontab_available", return_value=True)
    mocker.patch(
        "fetchtastic.setup_config.shutil.which", return_value="/usr/bin/crontab"
    )
    if failure == "exit_2":
        mocker.patch(
            "fetchtastic.setup_config.subprocess.run",
            return_value=mocker.MagicMock(
                returncode=2, stdout="", stderr="permission denied"
            ),
        )
    elif failure == "timeout":
        mocker.patch(
            "fetchtastic.setup_config.subprocess.run",
            side_effect=subprocess.TimeoutExpired("crontab", 30),
        )
    else:
        mocker.patch(
            "fetchtastic.setup_config.subprocess.run",
            side_effect=OSError("crontab disappeared"),
        )
    mock_input = mocker.patch("builtins.input")
    mock_input.side_effect = AssertionError("No prompts expected on unreadable crontab")
    mock_popen = mocker.patch("fetchtastic.setup_config.subprocess.Popen")
    mock_setup_cron = mocker.patch("fetchtastic.setup_config.setup_cron_job")
    mock_setup_reboot = mocker.patch("fetchtastic.setup_config.setup_reboot_cron_job")

    config = {"EXISTING": "value"}
    result = setup_config._setup_automation(config, False, lambda _: True)

    assert result == config
    assert "could not read the current crontab" in capsys.readouterr().out
    mock_setup_cron.assert_not_called()
    mock_setup_reboot.assert_not_called()
    mock_popen.assert_not_called()


def test_setup_automation_linux_missing_command_before_read_skips(mocker, capsys):
    """A missing crontab command skips before any read or prompt."""
    mocker.patch("fetchtastic.setup_config.platform.system", return_value="Linux")
    mocker.patch("fetchtastic.setup_config.is_termux", return_value=False)
    mocker.patch("fetchtastic.setup_config._crontab_available", return_value=False)
    mock_run = mocker.patch("fetchtastic.setup_config.subprocess.run")
    mock_input = mocker.patch("builtins.input")
    mock_input.side_effect = AssertionError("No prompts expected without crontab")

    assert setup_config._setup_automation({}, False, lambda _: True) == {}

    mock_run.assert_not_called()
    out = capsys.readouterr().out
    assert "command not found" in out
    assert "could not read the current crontab" not in out


def test_setup_automation_termux_missing_command_before_read_keeps_install_path(mocker):
    """Termux keeps the missing-command warning and the fresh install path."""
    mocker.patch("fetchtastic.setup_config.platform.system", return_value="Linux")
    mocker.patch("fetchtastic.setup_config.is_termux", return_value=True)
    mocker.patch("fetchtastic.setup_config._crontab_available", return_value=False)
    mock_run = mocker.patch("fetchtastic.setup_config.subprocess.run")
    mocker.patch(
        "fetchtastic.setup_config.check_boot_script_exists", return_value=False
    )
    mock_logger = mocker.patch("fetchtastic.setup_config.logger")
    mock_input = mocker.patch("builtins.input")
    mock_input.side_effect = ["h", "y"]  # hourly cron, boot script
    mock_install_crond = mocker.patch("fetchtastic.setup_config.install_crond")
    mock_setup_cron = mocker.patch("fetchtastic.setup_config.setup_cron_job")
    mock_setup_boot = mocker.patch("fetchtastic.setup_config.setup_boot_script")

    setup_config._setup_automation({}, False, lambda _: True)

    mock_run.assert_not_called()
    mock_install_crond.assert_called_once()
    mock_setup_cron.assert_called_once_with("hourly")
    mock_setup_boot.assert_called_once()
    warnings = [call.args[0] for call in mock_logger.warning.call_args_list]
    assert any("command not found" in warning for warning in warnings)
    unreadable = [w for w in warnings if "could not read the current crontab" in w]
    assert not unreadable


def test_setup_automation_termux_unreadable_read_skips_cron_keeps_boot(mocker, capsys):
    """Termux unreadable reads skip cron work but keep the boot-script flow."""
    mocker.patch("fetchtastic.setup_config.platform.system", return_value="Linux")
    mocker.patch("fetchtastic.setup_config.is_termux", return_value=True)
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
    mocker.patch(
        "fetchtastic.setup_config.check_boot_script_exists", return_value=False
    )
    mock_logger = mocker.patch("fetchtastic.setup_config.logger")
    mock_input = mocker.patch("builtins.input")
    mock_input.side_effect = ["y"]  # boot script only
    mock_install_crond = mocker.patch("fetchtastic.setup_config.install_crond")
    mock_setup_cron = mocker.patch("fetchtastic.setup_config.setup_cron_job")
    mock_setup_boot = mocker.patch("fetchtastic.setup_config.setup_boot_script")

    setup_config._setup_automation({}, False, lambda _: True)

    mock_setup_boot.assert_called_once()
    mock_install_crond.assert_not_called()
    mock_setup_cron.assert_not_called()
    warnings = [call.args[0] for call in mock_logger.warning.call_args_list]
    assert any("could not read the current crontab" in warning for warning in warnings)
    assert "Cron job added" not in capsys.readouterr().out


def test_linux_reconfigure_rereads_crontab_before_write_and_fails_closed(
    mocker, capsys
):
    """The write path re-reads the crontab freshly and refuses a failed read."""
    mocker.patch("fetchtastic.setup_config.platform.system", return_value="Linux")
    mocker.patch("fetchtastic.setup_config.is_termux", return_value=False)
    mocker.patch("fetchtastic.setup_config._crontab_available", return_value=True)
    mocker.patch(
        "fetchtastic.setup_config.shutil.which", return_value="/usr/bin/crontab"
    )
    mocker.patch(
        "fetchtastic.setup_config._resolve_fetchtastic_executable",
        return_value="/usr/bin/fetchtastic",
    )
    mock_run = mocker.patch(
        "fetchtastic.setup_config.subprocess.run",
        side_effect=[
            mocker.MagicMock(
                returncode=0,
                stdout="0 * * * * /usr/bin/fetchtastic download  # fetchtastic\n",
            ),
            mocker.MagicMock(returncode=2, stdout="", stderr="permission denied"),
        ],
    )
    mock_input = mocker.patch("builtins.input")
    mock_input.side_effect = ["y", "h", "n"]  # reconfigure, hourly, no reboot
    mock_popen = mocker.patch("fetchtastic.setup_config.subprocess.Popen")
    mocker.patch("fetchtastic.setup_config.remove_reboot_cron_job")

    setup_config._setup_automation({}, False, lambda _: True)

    assert mock_run.call_count == 2  # prompt snapshot plus fresh write re-read
    mock_popen.assert_not_called()
    assert "Cron job added" not in capsys.readouterr().out
