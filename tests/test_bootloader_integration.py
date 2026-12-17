"""Integration tests for the opt-in bootloader pipeline surface.

Covers the orchestrator's bootloader stage (default-off no-op, happy path,
deferred finalization, check failure, keep-1 cleanup), the download-summary
and notification wiring, and the ``--bootloaders`` CLI opt-in flag.

The HTTP boundary is mocked on ``requests.Session.request``; no test touches
the live manifest or release assets.
"""

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict
from unittest.mock import MagicMock

import pytest
import requests

from fetchtastic import cli as fetchtastic_cli
from fetchtastic.constants import NightlyRunState
from fetchtastic.download.bootloader import (
    BootloaderRunState,
    build_bootloader_plan,
    validate_bootloader_manifest,
)
from fetchtastic.download.cache import CacheManager
from fetchtastic.download.cli_integration import DownloadCLIIntegration
from fetchtastic.download.orchestrator import DownloadOrchestrator

pytestmark = [pytest.mark.unit, pytest.mark.core_downloads]


@pytest.fixture(autouse=True)
def capture_application_logs(caplog):
    # The application intentionally disables propagation to the root logger.
    logger = logging.getLogger("fetchtastic")
    logger.addHandler(caplog.handler)
    try:
        yield
    finally:
        logger.removeHandler(caplog.handler)


UF2_BYTES = b"bootloader-uf2-payload"
ZIP_BYTES = b"bootloader-zip-payload"


def digest(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def make_manifest() -> Dict[str, Any]:
    return {
        "manifestVersion": 1,
        "otafixReleaseTag": "2.6.3",
        "otafixBase": (
            "https://github.com/meshtastic/nRF52_Bootloader/releases/download/2.6.3"
        ),
        "otafixSupportedTargets": ["rak4631", "tracker-t1000-e"],
        "otafixBleDfuByTarget": {
            "rak4631": {
                "otafixBoardSlug": "wiscore_rak4631_board",
                "softDevice": "6.1.1",
                "sha256": digest(ZIP_BYTES),
            },
        },
        "otafixByBoardId": {
            "WisBlock-RAK4631-Board": {
                "otafixBoardSlug": "wiscore_rak4631_board",
                "sha256": digest(UF2_BYTES),
            },
        },
    }


def make_config(tmp_path, **overrides: Any) -> Dict[str, Any]:
    config: Dict[str, Any] = {
        "DOWNLOAD_DIR": str(tmp_path / "downloads"),
        "SAVE_FIRMWARE": True,
        "SELECTED_FIRMWARE_ASSETS": ["rak4631"],
        "CHECK_BOOTLOADERS": True,
    }
    config.update(overrides)
    return config


def make_orchestrator(tmp_path, config: Dict[str, Any]) -> DownloadOrchestrator:
    # The orchestrator builds its own cache manager; pin the cache dir via
    # the same manager instance the bootloader downloader receives.
    orchestrator = DownloadOrchestrator(config)
    orchestrator.cache_manager = CacheManager(cache_dir=str(tmp_path / "cache"))
    orchestrator.bootloader_downloader.cache_manager = orchestrator.cache_manager
    return orchestrator


def _mock_bootloader_http(mocker, manifest: Dict[str, Any]) -> Dict[str, bytes]:
    """Serve the manifest then the digest-matched asset bodies."""
    plan = build_bootloader_plan(validate_bootloader_manifest(manifest), ["rak4631"])
    bodies: Dict[str, bytes] = {
        target_plan.assets[0].url: UF2_BYTES for target_plan in plan.targets
    }
    bodies.update(
        {target_plan.assets[1].url: ZIP_BYTES for target_plan in plan.targets}
    )

    def fake_request(method: str, url: str, **_kwargs: Any):
        if url.endswith("maintenanceUf2"):
            return SimpleNamespace(
                status_code=200, json=lambda: manifest, raise_for_status=lambda: None
            )
        body = bodies.get(url)
        if body is None:
            raise AssertionError(f"unexpected bootloader request: {url}")

        class _AssetResponse:
            status_code = 200
            headers = {"Content-Length": str(len(body))}

            def close(self) -> None:
                pass

            def raise_for_status(self) -> None:
                return None

            def iter_content(self, chunk_size: int = 8192):
                yield body

        return _AssetResponse()

    mocker.patch("requests.Session.request", side_effect=fake_request)
    return bodies


def test_default_off_never_touches_network_or_files(tmp_path, mocker) -> None:
    config = make_config(tmp_path)
    del config["CHECK_BOOTLOADERS"]

    def fail_request(*_args: Any, **_kwargs: Any):
        raise AssertionError("network access attempted while bootloaders are off")

    mocker.patch("requests.Session.request", side_effect=fail_request)
    orchestrator = make_orchestrator(tmp_path, config)
    orchestrator._process_bootloaders()
    assert orchestrator.bootloader_run_state is BootloaderRunState.UNCHECKED
    assert orchestrator.latest_bootloader_tag is None
    assert not (tmp_path / "downloads" / "firmware" / "bootloaders").exists()
    assert orchestrator.download_results == []


def test_enabled_run_downloads_verifies_and_finalizes(tmp_path, mocker) -> None:
    config = make_config(tmp_path)
    # An unrecorded directory is not owned by Fetchtastic.
    bootloaders_root = tmp_path / "downloads" / "firmware" / "bootloaders"
    (bootloaders_root / "2.5.0").mkdir(parents=True)

    _mock_bootloader_http(mocker, make_manifest())
    orchestrator = make_orchestrator(tmp_path, config)
    orchestrator._process_bootloaders()

    assert orchestrator.bootloader_run_state is BootloaderRunState.FINALIZED
    assert orchestrator.latest_bootloader_tag == "2.6.3"
    tag_dir = bootloaders_root / "2.6.3"
    uf2_path = tag_dir / "update-wiscore_rak4631_board_bootloader-2.6.3_nosd.uf2"
    zip_path = tag_dir / "wiscore_rak4631_board_bootloader-2.6.3_s140_6.1.1.zip"
    assert uf2_path.read_bytes() == UF2_BYTES
    assert zip_path.read_bytes() == ZIP_BYTES
    assert (bootloaders_root / "2.5.0").is_dir()
    assert (bootloaders_root / "latest").is_symlink()

    bootloader_results = [
        r for r in orchestrator.download_results if r.file_type == "bootloader"
    ]
    assert len(bootloader_results) == 2
    assert all(r.success for r in bootloader_results)

    tracking = orchestrator.cache_manager.read_json(
        orchestrator.cache_manager.get_cache_file_path("bootloader_tracking.json")
    )
    assert tracking is not None and tracking["tag"] == "2.6.3"
    assert orchestrator.get_latest_bootloader_tag() == "2.6.3"


@pytest.mark.parametrize("remove_verified_asset", [False, True])
def test_failed_asset_defers_finalization_until_retry_succeeds(
    tmp_path, mocker, remove_verified_asset
) -> None:
    config = make_config(tmp_path)
    manifest = make_manifest()
    plan = build_bootloader_plan(validate_bootloader_manifest(manifest), ["rak4631"])
    urls = [asset.url for target in plan.targets for asset in target.assets]
    uf2_url, zip_url = urls

    retry_ready = False

    def failing_then_serving(method: str, url: str, **_kwargs: Any):
        if url.endswith("maintenanceUf2"):
            return SimpleNamespace(
                status_code=200, json=lambda: manifest, raise_for_status=lambda: None
            )
        if url == zip_url and not retry_ready:
            raise requests.ConnectionError("temporary ZIP failure")
        body = UF2_BYTES if url == uf2_url else ZIP_BYTES

        class _AssetResponse:
            status_code = 200
            headers = {"Content-Length": str(len(body))}

            def close(self) -> None:
                pass

            def raise_for_status(self) -> None:
                return None

            def iter_content(self, chunk_size: int = 8192):
                yield body

        return _AssetResponse()

    mocker.patch("requests.Session.request", side_effect=failing_then_serving)
    orchestrator = make_orchestrator(tmp_path, config)
    orchestrator._process_bootloaders()

    assert orchestrator.bootloader_run_state is BootloaderRunState.INCOMPLETE
    pending = orchestrator._pending_bootloader_plan
    assert pending is not None and pending.tag == plan.tag
    assert [t.target for t in pending.targets] == [t.target for t in plan.targets]
    tracking_file = orchestrator.cache_manager.get_cache_file_path(
        "bootloader_tracking.json"
    )
    assert orchestrator.cache_manager.read_json(tracking_file) is None

    if remove_verified_asset:
        Path(orchestrator.download_results[0].file_path).unlink()
    retry_ready = True
    orchestrator._retry_failed_downloads()
    assert not orchestrator.failed_downloads
    orchestrator._finalize_bootloaders_if_complete()
    if remove_verified_asset:
        assert orchestrator.bootloader_run_state is BootloaderRunState.INCOMPLETE
        assert orchestrator.cache_manager.read_json(tracking_file) is None
        return
    assert orchestrator.bootloader_run_state is BootloaderRunState.FINALIZED
    assert orchestrator.latest_bootloader_tag == "2.6.3"
    assert orchestrator.cache_manager.read_json(tracking_file)["tag"] == "2.6.3"


def test_manifest_failure_marks_check_failed(tmp_path, mocker) -> None:
    config = make_config(tmp_path)
    mocker.patch(
        "requests.Session.request",
        side_effect=requests.ConnectionError("manifest host down"),
    )
    orchestrator = make_orchestrator(tmp_path, config)
    orchestrator._process_bootloaders()
    assert orchestrator.bootloader_run_state is BootloaderRunState.CHECK_FAILED


def test_unmappable_targets_report_without_failure(tmp_path, mocker) -> None:
    config = make_config(tmp_path, SELECTED_FIRMWARE_ASSETS=["device-", "tbeam"])
    _mock_bootloader_http(mocker, make_manifest())
    orchestrator = make_orchestrator(tmp_path, config)
    orchestrator._process_bootloaders()
    assert orchestrator.bootloader_run_state is BootloaderRunState.UNCHECKED
    assert orchestrator.download_results == []
    assert not (tmp_path / "downloads" / "firmware" / "bootloaders").exists()


# ---------- summary and notification wiring ----------


def _summary_kwargs(**overrides: Any) -> Dict[str, Any]:
    kwargs: Dict[str, Any] = {
        "elapsed_seconds": 1.0,
        "downloaded_firmwares": [],
        "downloaded_client_apps": [],
        "downloaded_firmware_prereleases": [],
        "downloaded_client_app_prereleases": [],
        "failed_downloads": [],
        "latest_firmware_version": "",
        "latest_client_app_version": "",
        "new_firmware_versions": [],
        "new_client_app_versions": [],
    }
    kwargs.update(overrides)
    return kwargs


def _make_summary_orchestrator(
    download_results: list,
    bootloader_state: BootloaderRunState,
    latest_tag: Any = None,
) -> MagicMock:
    """Orchestrator stand-in exposing only what the summary reads."""
    orchestrator = MagicMock()
    orchestrator.download_results = download_results
    orchestrator.bootloader_run_state = bootloader_state
    orchestrator.nightly_run_state = NightlyRunState.UNCHECKED
    orchestrator.get_latest_bootloader_tag.return_value = latest_tag
    orchestrator.release_check_failed = False
    orchestrator.pipeline_lock_skipped = False
    orchestrator.wifi_skipped = False
    return orchestrator


def test_summary_reports_downloaded_bootloaders(tmp_path, mocker, caplog) -> None:
    from fetchtastic.download.interfaces import DownloadResult

    integration = DownloadCLIIntegration()
    integration.config = make_config(tmp_path)
    integration.orchestrator = _make_summary_orchestrator(
        [
            DownloadResult(
                success=True,
                release_tag="2.6.3",
                file_path="/x/update-wiscore_rak4631_board_bootloader-2.6.3_nosd.uf2",
                download_url="https://example.com/u.uf2",
                file_type="bootloader",
            )
        ],
        BootloaderRunState.FINALIZED,
        latest_tag="2.6.3",
    )
    integration.get_latest_versions = MagicMock(
        return_value={"firmware_prerelease": "", "client_app_prerelease": ""}
    )
    notifications: list[Dict[str, Any]] = []
    mocker.patch(
        "fetchtastic.download.cli_integration.send_download_completion_notification",
        side_effect=lambda config_, *args, **kwargs: notifications.append(kwargs),
    )
    with caplog.at_level("INFO", logger="fetchtastic"):
        integration.log_download_results_summary(
            **_summary_kwargs(downloaded_firmwares=["v1.0"])
        )
    assert "Downloaded nRF52 bootloader releases: 2.6.3" in caplog.text
    assert notifications, "completion notification should fire for firmware download"
    # NOTIFY_ON_BOOTLOADERS defaults off: no bootloader content in NTFY.
    assert notifications[0].get("downloaded_bootloaders") == []


def test_summary_includes_bootloaders_when_notifications_enabled(
    tmp_path, mocker
) -> None:
    from fetchtastic.download.interfaces import DownloadResult

    integration = DownloadCLIIntegration()
    integration.config = make_config(tmp_path, NOTIFY_ON_BOOTLOADERS=True)
    integration.orchestrator = _make_summary_orchestrator(
        [
            DownloadResult(
                success=True,
                release_tag="2.6.3",
                file_path="/x/update.uf2",
                download_url="https://example.com/u.uf2",
                file_type="bootloader",
            )
        ],
        BootloaderRunState.FINALIZED,
        latest_tag="2.6.3",
    )
    integration.get_latest_versions = MagicMock(
        return_value={"firmware_prerelease": "", "client_app_prerelease": ""}
    )
    notifications: list[Dict[str, Any]] = []
    mocker.patch(
        "fetchtastic.download.cli_integration.send_download_completion_notification",
        side_effect=lambda config_, *args, **kwargs: notifications.append(kwargs),
    )
    integration.log_download_results_summary(**_summary_kwargs())
    assert notifications
    assert notifications[0].get("downloaded_bootloaders") == ["2.6.3"]


def test_summary_check_failed_suppresses_up_to_date(tmp_path, mocker, caplog) -> None:
    integration = DownloadCLIIntegration()
    integration.config = make_config(tmp_path)
    integration.orchestrator = _make_summary_orchestrator(
        [], BootloaderRunState.CHECK_FAILED
    )
    integration.get_latest_versions = MagicMock(
        return_value={"firmware_prerelease": "", "client_app_prerelease": ""}
    )
    mocker.patch("fetchtastic.download.cli_integration.send_up_to_date_notification")
    with caplog.at_level("INFO", logger="fetchtastic"):
        integration.log_download_results_summary(**_summary_kwargs())
    assert "All assets are up to date" not in caplog.text
    assert "Bootloader check failed" in caplog.text


def test_summary_maintenance_does_not_suppress_up_to_date(
    tmp_path, mocker, caplog
) -> None:
    integration = DownloadCLIIntegration()
    integration.config = make_config(tmp_path)
    integration.orchestrator = _make_summary_orchestrator(
        [], BootloaderRunState.MAINTENANCE
    )
    integration.get_latest_versions = MagicMock(
        return_value={"firmware_prerelease": "", "client_app_prerelease": ""}
    )
    mocker.patch("fetchtastic.download.cli_integration.send_up_to_date_notification")
    with caplog.at_level("INFO", logger="fetchtastic"):
        integration.log_download_results_summary(**_summary_kwargs())
    assert "All assets are up to date" in caplog.text


# ---------- CLI opt-in flag ----------


class _StubIntegration:
    def __init__(self) -> None:
        self.received: Dict[str, Any] = {}

    def main(self, config, force_refresh=False):
        self.received["config"] = config
        self.received["force_refresh"] = force_refresh
        from fetchtastic.download.cli_integration import DownloadReport

        return DownloadReport.empty()

    def log_download_results_summary(self, **kwargs):
        self.received["summary"] = kwargs


def test_download_flag_enables_bootloaders_for_the_run(tmp_path, monkeypatch) -> None:
    config: Dict[str, Any] = {"DOWNLOAD_DIR": str(tmp_path)}
    integration = _StubIntegration()
    args = SimpleNamespace(clear_cache=False, force_download=False, bootloaders=True)
    fetchtastic_cli._handle_download_subcommand(args, integration, config)
    assert integration.received["config"]["CHECK_BOOTLOADERS"] is True


def test_download_without_flag_leaves_bootloaders_off(tmp_path) -> None:
    config: Dict[str, Any] = {"DOWNLOAD_DIR": str(tmp_path)}
    integration = _StubIntegration()
    args = SimpleNamespace(clear_cache=False, force_download=False, bootloaders=False)
    fetchtastic_cli._handle_download_subcommand(args, integration, config)
    assert "CHECK_BOOTLOADERS" not in integration.received["config"]


@pytest.mark.parametrize("key", ["SELECTED_FIRMWARE_ASSETS", "EXTRACT_PATTERNS"])
def test_invalid_selection_fails_check_before_manifest_fetch(tmp_path, mocker, key):
    config = make_config(tmp_path, **{key: ["rak4631", 42]})
    request = mocker.patch("requests.Session.request")
    orchestrator = make_orchestrator(tmp_path, config)
    orchestrator._process_bootloaders()
    assert orchestrator.bootloader_run_state is BootloaderRunState.CHECK_FAILED
    request.assert_not_called()
    assert not orchestrator.download_results


@pytest.mark.parametrize(
    "state", [BootloaderRunState.CHECK_FAILED, BootloaderRunState.INCOMPLETE]
)
def test_pipeline_debug_summary_does_not_report_failed_bootloader_check_up_to_date(
    tmp_path, mocker, state
):
    orchestrator = make_orchestrator(tmp_path, make_config(tmp_path))
    orchestrator.bootloader_run_state = state
    debug = mocker.patch("fetchtastic.download.orchestrator.logger.debug")
    orchestrator._log_download_summary(0.0)
    assert all(
        call.args != ("All assets are up to date.",) for call in debug.call_args_list
    )
