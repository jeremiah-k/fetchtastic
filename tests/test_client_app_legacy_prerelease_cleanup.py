"""Legacy latest_client_app_prerelease.json cleanup/reconciliation tests."""

import json
import logging
from pathlib import Path

import pytest

from fetchtastic.constants import APP_DIR_NAME
from fetchtastic.download.cache import CacheManager
from fetchtastic.download.client_app import MeshtasticClientAppDownloader
from fetchtastic.download.interfaces import Release

pytestmark = [pytest.mark.unit, pytest.mark.core_downloads]


@pytest.fixture
def downloader(tmp_path):
    config = {
        "DOWNLOAD_DIR": str(tmp_path / "downloads"),
        "SAVE_CLIENT_APPS": True,
        "CHECK_APP_PRERELEASES": True,
        "SELECTED_APP_ASSETS": ["*"],
        "APP_VERSIONS_TO_KEEP": 2,
        "EXCLUDE_PATTERNS": [],
    }
    cache = CacheManager(cache_dir=str(tmp_path / "cache"))
    dl = MeshtasticClientAppDownloader(config, cache)
    (tmp_path / "downloads" / APP_DIR_NAME).mkdir(parents=True, exist_ok=True)
    return dl


def _legacy_tracking_path(dl: MeshtasticClientAppDownloader) -> Path:
    return Path(dl.get_prerelease_tracking_file())


def _write_legacy_tracking(dl: MeshtasticClientAppDownloader, payload: dict) -> Path:
    path = _legacy_tracking_path(dl)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _read_legacy_tracking(dl: MeshtasticClientAppDownloader) -> dict:
    return json.loads(_legacy_tracking_path(dl).read_text(encoding="utf-8"))


def _superseded_releases() -> list[Release]:
    return [
        Release(
            tag_name="v2.8.6",
            prerelease=False,
            published_at="2026-08-01T00:00:00Z",
        ),
        Release(
            tag_name="v2.8.6-closed.1",
            prerelease=True,
            published_at="2026-07-31T00:00:00Z",
        ),
    ]


def _active_releases() -> list[Release]:
    return [
        Release(
            tag_name="v2.7.14",
            prerelease=False,
            published_at="2026-02-01T00:00:00Z",
        ),
        Release(
            tag_name="v2.8.0-open.1",
            prerelease=True,
            published_at="2026-02-05T00:00:00Z",
        ),
        Release(
            tag_name="v2.8.0-closed.8",
            prerelease=True,
            published_at="2026-02-10T00:00:00Z",
        ),
    ]


def test_cleanup_removes_stale_legacy_tracking_without_active_prereleases(
    downloader, caplog
):
    path = _write_legacy_tracking(downloader, {"latest_version": "v2.8.6-closed.1"})
    with caplog.at_level(logging.INFO):
        downloader.cleanup_prerelease_directories(
            cached_releases=_superseded_releases()
        )
    assert not path.exists()
    assert any(
        "stale" in record.getMessage().lower()
        and "prerelease" in record.getMessage().lower()
        for record in caplog.records
    )


def test_manage_removes_stale_legacy_tracking_without_active_prereleases(
    downloader, caplog
):
    path = _write_legacy_tracking(downloader, {"latest_version": "v2.8.6-closed.1"})
    with caplog.at_level(logging.INFO):
        downloader.manage_prerelease_tracking_files(
            cached_releases=_superseded_releases()
        )
    assert not path.exists()
    assert any(
        "stale" in record.getMessage().lower()
        and "prerelease" in record.getMessage().lower()
        for record in caplog.records
    )


def test_cleanup_reconciles_stale_legacy_tracking_to_newest_completed_active_prerelease(
    downloader, mocker
):
    mocker.patch.object(
        downloader,
        "is_release_complete",
        side_effect=lambda release: release.tag_name == "v2.8.0-closed.8",
    )
    path = _write_legacy_tracking(downloader, {"latest_version": "v2.8.6-closed.1"})
    downloader.cleanup_prerelease_directories(cached_releases=_active_releases())
    assert path.exists()
    data = _read_legacy_tracking(downloader)
    assert data["latest_version"] == "v2.8.0-closed.8"
    assert data["file_type"] == "client_app_prerelease"


def test_manage_reconciles_stale_legacy_tracking_to_newest_completed_active_prerelease(
    downloader, mocker
):
    mocker.patch.object(
        downloader,
        "is_release_complete",
        side_effect=lambda release: release.tag_name == "v2.8.0-closed.8",
    )
    path = _write_legacy_tracking(downloader, {"latest_version": "v2.8.6-closed.1"})
    downloader.manage_prerelease_tracking_files(cached_releases=_active_releases())
    assert path.exists()
    data = _read_legacy_tracking(downloader)
    assert data["latest_version"] == "v2.8.0-closed.8"
    assert data["file_type"] == "client_app_prerelease"


def test_cleanup_preserves_stale_legacy_tracking_when_active_incomplete(
    downloader, mocker
):
    mocker.patch.object(downloader, "is_release_complete", return_value=False)
    original = {"latest_version": "v2.8.6-closed.1"}
    _write_legacy_tracking(downloader, original)
    downloader.cleanup_prerelease_directories(cached_releases=_active_releases())
    assert _read_legacy_tracking(downloader) == original


def test_manage_preserves_stale_legacy_tracking_when_active_incomplete(
    downloader, mocker
):
    mocker.patch.object(downloader, "is_release_complete", return_value=False)
    original = {"latest_version": "v2.8.6-closed.1"}
    _write_legacy_tracking(downloader, original)
    downloader.manage_prerelease_tracking_files(cached_releases=_active_releases())
    assert _read_legacy_tracking(downloader) == original


def test_manage_preserves_legacy_tracking_when_discovery_fails(downloader, mocker):
    original = {"latest_version": "v2.8.6-closed.1"}
    _write_legacy_tracking(downloader, original)

    def _fail_fetch(limit=None):
        downloader.last_releases_fetch_failed = True
        return []

    mocker.patch.object(downloader, "get_releases", side_effect=_fail_fetch)
    downloader.manage_prerelease_tracking_files()
    assert _read_legacy_tracking(downloader) == original


def test_update_tracking_does_not_lower_completed_marker(downloader):
    path = _write_legacy_tracking(downloader, {"latest_version": "v2.8.0-open.2"})
    assert downloader.update_prerelease_tracking("v2.8.0-closed.8") is True
    assert _read_legacy_tracking(downloader)["latest_version"] == "v2.8.0-open.2"

    assert downloader.update_prerelease_tracking("v2.8.0-open.3") is True
    assert path.exists()
    assert _read_legacy_tracking(downloader)["latest_version"] == "v2.8.0-open.3"


def test_legacy_tracking_kept_when_tag_is_in_active_set(downloader):
    original = {
        "latest_version": "v2.8.0-open.1",
        "file_type": "client_app_prerelease",
        "sentinel": "keep-me",
    }
    path = _write_legacy_tracking(downloader, original)
    downloader.cleanup_prerelease_directories(cached_releases=_active_releases())
    assert path.exists()
    assert _read_legacy_tracking(downloader) == original


def test_disabled_prereleases_leave_legacy_tracking_untouched(downloader):
    downloader.config["CHECK_APP_PRERELEASES"] = False
    original = {"latest_version": "v2.8.6-closed.1"}
    path = _write_legacy_tracking(downloader, original)

    downloader.cleanup_prerelease_directories(cached_releases=_superseded_releases())
    assert path.exists()
    assert _read_legacy_tracking(downloader) == original

    downloader.manage_prerelease_tracking_files(cached_releases=_superseded_releases())
    assert path.exists()
    assert _read_legacy_tracking(downloader) == original


def test_missing_legacy_tracking_file_is_noop(downloader):
    path = _legacy_tracking_path(downloader)
    assert not path.exists()

    downloader.cleanup_prerelease_directories(cached_releases=_superseded_releases())
    assert not path.exists()

    path.parent.mkdir(parents=True, exist_ok=True)
    downloader.cleanup_prerelease_directories(cached_releases=_active_releases())
    assert not path.exists()

    downloader.manage_prerelease_tracking_files(cached_releases=_superseded_releases())
    assert not path.exists()

    downloader.manage_prerelease_tracking_files(cached_releases=_active_releases())
    assert not path.exists()


def test_cleanup_preserves_legacy_tracking_when_discovery_failed(downloader, mocker):
    mocker.patch.object(downloader, "is_release_complete", return_value=True)
    original = {"latest_version": "v2.8.6-closed.1"}
    _write_legacy_tracking(downloader, original)
    downloader.last_releases_fetch_failed = True
    downloader.cleanup_prerelease_directories(cached_releases=_active_releases())
    assert _read_legacy_tracking(downloader) == original


def test_cleanup_skips_failed_cached_release_list_without_refetching(
    downloader, mocker
):
    original = {"latest_version": "v2.8.6-closed.1"}
    _write_legacy_tracking(downloader, original)
    downloader.last_releases_fetch_failed = True
    get_releases = mocker.patch.object(
        downloader, "get_releases", side_effect=AssertionError("must not refetch")
    )
    downloader.cleanup_old_versions(2, cached_releases=[])
    assert get_releases.call_count == 0
    assert _read_legacy_tracking(downloader) == original


def test_manage_preserves_tracking_for_failed_cached_release_list(downloader):
    original = {"latest_version": "v2.8.6-closed.1"}
    _write_legacy_tracking(downloader, original)
    downloader.last_releases_fetch_failed = True
    downloader.manage_prerelease_tracking_files(cached_releases=[])
    assert _read_legacy_tracking(downloader) == original
