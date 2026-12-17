"""
Comprehensive tests for FirmwareReleaseDownloader functionality.

This module tests the core firmware download behaviors that were
previously handled by the legacy downloader module, ensuring they work
correctly with the new modular architecture.
"""

import json
import os
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import requests

from fetchtastic.download.cache import CacheManager
from fetchtastic.download.firmware import FirmwareReleaseDownloader
from fetchtastic.download.interfaces import Asset, Release

pytestmark = [pytest.mark.unit, pytest.mark.core_downloads]


@pytest.fixture
def test_config():
    """
    Provides a test configuration dictionary for the firmware downloader.

    Returns:
        dict: Configuration mapping with keys:
            - DOWNLOAD_DIR (str): base path for test downloads.
            - FIRMWARE_VERSIONS_TO_KEEP (int): number of firmware version directories to retain.
            - SELECTED_PATTERNS (list[str]): filename patterns to include.
            - EXCLUDE_PATTERNS (list[str]): filename patterns to exclude.
            - GITHUB_TOKEN (str): token used for GitHub API authentication in tests.
            - CHECK_FIRMWARE_PRERELEASES (bool): whether prerelease firmware should be considered.
    """
    return {
        "DOWNLOAD_DIR": "/tmp/test_firmware",
        "FIRMWARE_VERSIONS_TO_KEEP": 2,
        "SELECTED_PATTERNS": ["rak4631"],
        "EXCLUDE_PATTERNS": ["*debug*"],
        "GITHUB_TOKEN": "test_token",
        "CHECK_FIRMWARE_PRERELEASES": True,
    }


@pytest.fixture
def firmware_downloader(test_config):
    """
    Create a FirmwareReleaseDownloader configured for tests.

    Parameters:
        test_config (dict): Configuration dictionary for the downloader (e.g., download directory,
            retention settings, GitHub token, prerelease check flag) used by tests.

    Returns:
        FirmwareReleaseDownloader: An instance of FirmwareReleaseDownloader initialized with the
        provided configuration and a fresh CacheManager.
    """
    cache_manager = CacheManager()
    return FirmwareReleaseDownloader(test_config, cache_manager)


class TestFirmwareReleaseDownloader:
    """Test suite for FirmwareReleaseDownloader functionality."""

    def test_initialization(self, test_config):
        """Test firmware downloader initialization."""
        cache_manager = CacheManager()
        downloader = FirmwareReleaseDownloader(test_config, cache_manager)
        assert downloader.download_dir == test_config["DOWNLOAD_DIR"]
        assert downloader.config == test_config

    def test_get_target_path_for_release(self, firmware_downloader):
        """Test getting target path for firmware release."""
        release_tag = "v2.7.14"
        file_name = "firmware-rak4631-2.7.14.bin"

        target_path = firmware_downloader.get_target_path_for_release(
            release_tag, file_name
        )

        expected_path = os.path.join(
            firmware_downloader.download_dir, "firmware", release_tag, file_name
        )
        assert target_path == expected_path

    def test_get_assets(self, firmware_downloader):
        """Test getting assets from a release."""
        release = Release(
            tag_name="v2.7.14",
            prerelease=False,
            published_at="2025-01-20T12:00:00Z",
        )
        asset = Asset(
            name="firmware-rak4631-2.7.14.bin",
            download_url="https://example.com/firmware.bin",
            size=1024000,
        )
        release.assets.append(asset)

        assets = firmware_downloader.get_assets(release)

        assert len(assets) == 1
        assert assets[0].name == "firmware-rak4631-2.7.14.bin"

    def test_get_download_url(self, firmware_downloader):
        """Test getting download URL for an asset."""
        asset = Asset(
            name="firmware-rak4631-2.7.14.bin",
            download_url="https://example.com/firmware.bin",
            size=1024000,
        )

        download_url = firmware_downloader.get_download_url(asset)

        assert download_url == "https://example.com/firmware.bin"

    @patch("fetchtastic.download.firmware.FirmwareReleaseDownloader.download")
    @patch("fetchtastic.download.firmware.FirmwareReleaseDownloader.verify")
    @patch("fetchtastic.download.firmware.FirmwareReleaseDownloader.is_asset_complete")
    def test_download_firmware_success(
        self, mock_is_complete, mock_verify, mock_download, firmware_downloader
    ):
        """Test successful firmware download."""
        mock_is_complete.return_value = False
        mock_download.return_value = True
        mock_verify.return_value = True

        release = Release(tag_name="v2.7.14", prerelease=False)
        asset = Asset(
            name="firmware-rak4631-2.7.14.bin",
            download_url="https://example.com/firmware.bin",
            size=1024000,
        )

        result = firmware_downloader.download_firmware(release, asset)

        assert result.success is True
        assert result.release_tag == "v2.7.14"
        assert result.file_type == "firmware"

    @patch("fetchtastic.download.firmware.FirmwareReleaseDownloader.download")
    @patch("fetchtastic.download.firmware.FirmwareReleaseDownloader.verify")
    @patch("fetchtastic.download.firmware.FirmwareReleaseDownloader.is_asset_complete")
    def test_download_firmware_already_exists(
        self, mock_is_complete, mock_verify, mock_download, firmware_downloader
    ):
        """Test firmware download when file already exists."""
        mock_is_complete.return_value = True

        release = Release(tag_name="v2.7.14", prerelease=False)
        asset = Asset(
            name="firmware-rak4631-2.7.14.bin",
            download_url="https://example.com/firmware.bin",
            size=1024000,
        )

        result = firmware_downloader.download_firmware(release, asset)

        assert result.success is True
        assert result.was_skipped is True
        assert result.file_type == "firmware"

    def test_cleanup_old_versions(self, firmware_downloader, tmp_path):
        """Test cleanup of old firmware versions."""
        firmware_downloader.download_dir = str(tmp_path)

        # Create multiple version directories
        for version in ["v2.7.10", "v2.7.11", "v2.7.12", "v2.7.13", "v2.7.14"]:
            version_dir = tmp_path / "firmware" / version
            version_dir.mkdir(parents=True)

        firmware_downloader.get_releases = Mock(
            return_value=[Release(tag_name="v2.7.14"), Release(tag_name="v2.7.13")]
        )
        firmware_downloader.cleanup_old_versions(keep_limit=2)

        # Should keep 2 newest versions
        remaining_dirs = list((tmp_path / "firmware").iterdir())
        assert len(remaining_dirs) == 2

        # Check that the newest versions are kept
        remaining_names = [d.name for d in remaining_dirs]
        assert "v2.7.14" in remaining_names
        assert "v2.7.13" in remaining_names

    def test_cleanup_old_versions_preserves_legacy_nested_bootloaders(
        self, firmware_downloader, tmp_path
    ):
        """Legacy firmware/bootloaders is not a release and survives retention."""
        firmware_downloader.download_dir = str(tmp_path)
        firmware_downloader.config["FILTER_REVOKED_RELEASES"] = False

        for version in ["v2.7.10", "v2.7.14"]:
            (tmp_path / "firmware" / version).mkdir(parents=True)

        bootloaders_dir = tmp_path / "firmware" / "bootloaders"
        tag_dir = bootloaders_dir / "2.6.3"
        tag_dir.mkdir(parents=True)
        uf2_name = "update-wiscore_rak4631_board_bootloader-2.6.3_nosd.uf2"
        (tag_dir / uf2_name).write_bytes(b"uf2")
        (bootloaders_dir / "latest").symlink_to("2.6.3")

        releases = [Release(tag_name="v2.7.14"), Release(tag_name="v2.7.13")]
        firmware_downloader.cleanup_old_versions(keep_limit=1, cached_releases=releases)

        remaining = sorted(p.name for p in (tmp_path / "firmware").iterdir())
        assert remaining == ["bootloaders", "v2.7.14"]
        assert (tag_dir / uf2_name).read_bytes() == b"uf2"
        assert (bootloaders_dir / "latest").is_symlink()

    def test_cleanup_old_versions_leaves_sibling_bootloaders(
        self, firmware_downloader, tmp_path
    ):
        """Sibling bootloaders storage is outside the firmware cleanup tree."""
        firmware_downloader.download_dir = str(tmp_path)
        firmware_downloader.config["FILTER_REVOKED_RELEASES"] = False

        for version in ["v2.7.10", "v2.7.14"]:
            (tmp_path / "firmware" / version).mkdir(parents=True)
        sibling = tmp_path / "bootloaders" / "2.6.3"
        sibling.mkdir(parents=True)
        asset = sibling / "update-wiscore_rak4631_board_bootloader-2.6.3_nosd.uf2"
        asset.write_bytes(b"uf2")

        releases = [Release(tag_name="v2.7.14"), Release(tag_name="v2.7.13")]
        firmware_downloader.cleanup_old_versions(keep_limit=1, cached_releases=releases)

        assert asset.read_bytes() == b"uf2"
        assert sorted(p.name for p in (tmp_path / "firmware").iterdir()) == ["v2.7.14"]

    def test_cleanup_uses_fresh_release_list_without_refetch(
        self, test_config, tmp_path
    ):
        """A fresh release list shorter than the fetch window is used as-is.

        GitHub can return fewer public releases than requested (drafts are
        hidden), so gating on len(cached) >= fetch window is unsatisfiable
        for such repos and forced a redundant refetch on every run.
        """
        cache_manager = CacheManager(str(tmp_path / "cache"))
        downloader = FirmwareReleaseDownloader(test_config, cache_manager)
        downloader.download_dir = str(tmp_path)

        for version in ["v2.7.10", "v2.7.11", "v2.7.12"]:
            (tmp_path / "firmware" / version).mkdir(parents=True)

        fresh_releases = [
            Release(tag_name="v2.7.12"),
            Release(tag_name="v2.7.11"),
            Release(tag_name="v2.7.10"),
        ]
        downloader.get_releases = Mock(return_value=fresh_releases)
        downloader.cleanup_old_versions(keep_limit=2, cached_releases=fresh_releases)

        downloader.get_releases.assert_not_called()
        remaining = sorted(d.name for d in (tmp_path / "firmware").iterdir())
        assert remaining == ["v2.7.11", "v2.7.12"]

    def test_cleanup_fetches_when_no_release_list_provided(self, test_config, tmp_path):
        """Without a cached list, cleanup fetches releases itself."""
        cache_manager = CacheManager(str(tmp_path / "cache"))
        downloader = FirmwareReleaseDownloader(test_config, cache_manager)
        downloader.download_dir = str(tmp_path)
        (tmp_path / "firmware" / "v2.7.12").mkdir(parents=True)

        downloader.get_releases = Mock(
            return_value=[
                Release(tag_name="v2.7.12"),
                Release(tag_name="v2.7.11"),
                Release(tag_name="v2.7.10"),
            ]
        )
        downloader.cleanup_old_versions(keep_limit=2)

        downloader.get_releases.assert_called_once()
        assert list((tmp_path / "firmware").iterdir())

    def test_get_latest_release_tag(self, test_config, tmp_path):
        """Test getting the latest release tag."""
        cache_manager = CacheManager(str(tmp_path))
        downloader = FirmwareReleaseDownloader(test_config, cache_manager)
        json_file = cache_manager.get_cache_file_path(downloader.latest_release_file)
        Path(json_file).write_text(json.dumps({"latest_version": "v2.7.14"}))

        latest_tag = downloader.get_latest_release_tag()

        assert latest_tag == "v2.7.14"

    def test_get_latest_release_tag_no_file(self, test_config, tmp_path):
        """Test getting latest release tag when file doesn't exist."""
        cache_manager = CacheManager(str(tmp_path))
        downloader = FirmwareReleaseDownloader(test_config, cache_manager)

        latest_tag = downloader.get_latest_release_tag()

        assert latest_tag is None

    def test_should_download_prerelease_disabled(self, firmware_downloader):
        """Test prerelease download check when prereleases are disabled."""
        firmware_downloader.config["CHECK_FIRMWARE_PRERELEASES"] = False

        result = firmware_downloader.should_download_prerelease("v2.7.15-rc1")

        assert result is False

    def test_should_download_prerelease_enabled(self, firmware_downloader):
        """Test prerelease download check when prereleases are enabled."""
        firmware_downloader.config["CHECK_FIRMWARE_PRERELEASES"] = True

        with patch("os.path.exists", return_value=False):
            result = firmware_downloader.should_download_prerelease("v2.7.15-rc1")

            assert result is True

    def test_cleanup_superseded_prereleases(self, firmware_downloader, tmp_path):
        """Test cleanup of superseded prereleases."""
        firmware_downloader.download_dir = str(tmp_path)
        latest_release_tag = "v2.7.14"

        # Create prerelease directory structure
        prerelease_dir = tmp_path / "firmware" / "prerelease"
        prerelease_dir.mkdir(parents=True)

        # Create some old prerelease directories
        old_prerelease = prerelease_dir / "firmware-2.7.12.abcdef"
        old_prerelease.mkdir()

        result = firmware_downloader.cleanup_superseded_prereleases(latest_release_tag)

        # Should return boolean indicating if cleanup was performed
        assert isinstance(result, bool)

    def test_get_prerelease_tracking_file(self, firmware_downloader):
        """Test getting prerelease tracking file path."""
        tracking_file = firmware_downloader.get_prerelease_tracking_file()

        expected_path = firmware_downloader.cache_manager.get_cache_file_path(
            firmware_downloader.latest_prerelease_file
        )
        assert tracking_file == expected_path

    def test_handle_prereleases(self, firmware_downloader):
        """Test prerelease handling functionality."""
        firmware_downloader.config["CHECK_FIRMWARE_PRERELEASES"] = True

        # Create some releases including prereleases
        releases = [
            Release(tag_name="v2.7.14", prerelease=False),
            Release(tag_name="v2.7.15-rc1", prerelease=True),
            Release(tag_name="v2.7.15-rc2", prerelease=True),
        ]

        filtered_prereleases = firmware_downloader.handle_prereleases(releases)

        # Firmware GitHub prerelease flags are treated as stable.
        assert filtered_prereleases == []

    def test_orchestrator_firmware_download_config(self, tmp_path):
        """
        Verify DownloadOrchestrator initializes with expected components and configuration.

        Asserts that the orchestrator stores the provided config, has non-null firmware_downloader and cache_manager, and starts with empty download_results and failed_downloads lists.
        """
        from fetchtastic.download.orchestrator import DownloadOrchestrator

        # Test orchestrator can be initialized with proper configuration
        config = {
            "DOWNLOAD_DIR": str(tmp_path),
            "FIRMWARE_VERSIONS_TO_KEEP": 2,
            "SELECTED_FIRMWARE_ASSETS": ["test"],
            "CHECK_FIRMWARE_PRERELEASES": True,
            "GITHUB_TOKEN": "test_token",
        }

        orchestrator = DownloadOrchestrator(config)

        # Verify orchestrator is properly initialized
        assert orchestrator.config == config
        assert orchestrator.firmware_downloader is not None
        assert orchestrator.cache_manager is not None
        assert orchestrator.download_results == []
        assert orchestrator.failed_downloads == []

    def test_error_handling_api_failure(self, firmware_downloader):
        """Test error handling with API failures."""
        with (
            patch(
                "fetchtastic.download.github_source.make_github_api_request",
                side_effect=requests.RequestException("API Error"),
            ),
            patch(
                "fetchtastic.download.cache.CacheManager.read_releases_cache_entry",
                return_value=None,
            ),
        ):
            releases = firmware_downloader.get_releases()
            assert releases == []

    def test_configuration_persistence(self, firmware_downloader):
        """Test that configuration is properly stored and accessible."""
        assert firmware_downloader.config is not None
        assert "DOWNLOAD_DIR" in firmware_downloader.config
        assert "FIRMWARE_VERSIONS_TO_KEEP" in firmware_downloader.config

    def test_file_operations_integration(self, firmware_downloader):
        """Test integration with file operations."""
        # Test that file_operations attribute exists
        assert hasattr(firmware_downloader, "file_operations")
        assert firmware_downloader.file_operations is not None
