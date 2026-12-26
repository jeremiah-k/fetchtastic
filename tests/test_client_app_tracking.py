"""Client-app selection integration, latest-release tracking, and backfill isolation.

Three behavior groups are covered here:

1. Selection integration: the orchestrator must use the real downloader
   class's ``get_selected_assets`` / ``describe_unmatched_client_app_selection``
   when the class provides them and must keep the legacy
   ``get_assets`` + ``should_download_asset`` path for downloaders whose class
   does not define the new API (e.g. Mock-based tests).
2. Latest client-app tracking: run-scoped latest successful/completed stable
   release (semantic max with deterministic tie-break) recorded by
   ``_process_client_app_downloads``, reset by ``run_download_pipeline``,
   recorded by ``update_version_tracking`` only when processing succeeded, and
   a semantic-max fallback for direct ``update_version_tracking`` calls and
   ``get_latest_versions`` display.
3. Prerelease backfill isolation: backfilled older prerelease tags still
   download and update tracking but must not appear in the report/notification
   prerelease lists; newer tags do.
"""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from fetchtastic.constants import (
    FILE_TYPE_CLIENT_APP,
    FILE_TYPE_CLIENT_APP_PRERELEASE,
)
from fetchtastic.download.cli_integration import DownloadCLIIntegration
from fetchtastic.download.interfaces import DownloadResult, Release
from fetchtastic.download.orchestrator import DownloadOrchestrator
from fetchtastic.download.version import VersionManager

pytestmark = [pytest.mark.unit, pytest.mark.core_downloads]


def _release(tag, assets=("app-release.apk",), prerelease=False):
    """Build a Release with simple named assets."""
    release = Release(tag_name=tag, prerelease=prerelease)
    for name in assets:
        release.assets.append(SimpleNamespace(name=name))
    return release


class FakeSelectedAssetsDownloader:
    """Fake exposing the new selection API at class level.

    ``get_selected_assets`` and ``describe_unmatched_client_app_selection``
    are defined on the class so the orchestrator's class-level capability
    check finds them. The legacy ``get_assets`` path records its calls so
    tests can prove the new API bypasses it.
    """

    def __init__(self):
        self.last_releases_fetch_failed = False
        self.releases: list[Release] = []
        self.prereleases: list[Release] = []
        self.selected_by_tag: dict = {}
        self.unmatched_by_tag: dict = {}
        self.complete_tags: set = set()
        self.prerelease_tags: set = set()
        self.newer_prerelease_tags: set = set()
        self.tracked_prerelease_tag = None
        self.tracked_latest_tag = None
        self.pointer_updates: list = []
        self.tracking_updates: list = []
        self.prerelease_tracking_updates: list = []
        self.downloaded_tags: list = []
        self.legacy_get_asset_tags: list = []

    # Legacy selection API: must be bypassed when the class-level API exists.
    def get_assets(self, release):
        self.legacy_get_asset_tags.append(release.tag_name)
        return []

    def should_download_asset(self, asset_name):
        return True

    # New selection API (shared lane contract).
    def get_selected_assets(self, release):
        return list(self.selected_by_tag.get(release.tag_name, []))

    def describe_unmatched_client_app_selection(self, release):
        return self.unmatched_by_tag.get(release.tag_name)

    def migrate_legacy_layout(self):
        return None

    def has_local_snapshot_builds(self):
        return False

    def get_releases(self, limit=None):
        return list(self.releases)

    def update_release_history(self, releases):
        return {}

    def ensure_release_notes(self, release):
        return None

    def format_release_log_suffix(self, release):
        return ""

    def is_release_complete(self, release):
        return release.tag_name in self.complete_tags

    def handle_prereleases(self, releases):
        return list(self.prereleases)

    def should_download_prerelease(self, prerelease_tag):
        return prerelease_tag in self.newer_prerelease_tags

    def download_app(self, release, asset):
        self.downloaded_tags.append(release.tag_name)
        file_type = (
            FILE_TYPE_CLIENT_APP_PRERELEASE
            if release.tag_name in self.prerelease_tags
            else FILE_TYPE_CLIENT_APP
        )
        return DownloadResult(
            success=True,
            release_tag=release.tag_name,
            file_path=f"/tmp/app/{release.tag_name}/{asset.name}",
            file_type=file_type,
        )

    def update_prerelease_tracking(self, prerelease_tag):
        self.prerelease_tracking_updates.append(prerelease_tag)
        self.tracked_prerelease_tag = prerelease_tag
        return True

    def update_latest_pointer_for_release(self, release):
        self.pointer_updates.append(release.tag_name)
        return True

    def get_latest_release_tag(self):
        return self.tracked_latest_tag

    def update_latest_release_tag(self, release_tag):
        self.tracking_updates.append(release_tag)
        self.tracked_latest_tag = release_tag
        return True

    def get_latest_prerelease_tag(self, releases=None):
        return self.tracked_prerelease_tag

    def cleanup_superseded_snapshots(self):
        return None


@pytest.fixture
def orchestrator(tmp_path):
    """Orchestrator with real managers; downloaders stay offline-safe."""
    orch = DownloadOrchestrator(
        {
            "DOWNLOAD_DIR": str(tmp_path / "downloads"),
            "SAVE_CLIENT_APPS": True,
            "APP_VERSIONS_TO_KEEP": 5,
        }
    )
    # Avoid firmware release fetches in update_version_tracking().
    orch.firmware_releases = []
    return orch


class TestSelectedAssetsIntegration:
    """Orchestrator uses the class-level selection API when available."""

    def test_stable_release_with_empty_selection_and_unmatched_is_skipped(
        self, orchestrator
    ):
        """Empty selection + unmatched description: skip, warn, never successful."""
        fake = FakeSelectedAssetsDownloader()
        newest = _release("v2.7.10")
        older = _release("v2.7.9")
        fake.releases = [newest, older]
        fake.selected_by_tag = {"v2.7.10": [], "v2.7.9": list(older.assets)}
        fake.unmatched_by_tag = {
            "v2.7.10": "pattern 'rak4631' matched no asset; published: app-release.apk"
        }
        fake.complete_tags = {"v2.7.9"}
        orchestrator.client_app_downloader = fake

        with (
            patch("fetchtastic.download.orchestrator.logger") as mock_logger,
            patch.object(orchestrator, "_manage_prerelease_tracking"),
        ):
            orchestrator._process_client_app_downloads()
            orchestrator.update_version_tracking()

        assert fake.downloaded_tags == []
        assert fake.legacy_get_asset_tags == []
        assert fake.pointer_updates == ["v2.7.9"]
        assert orchestrator.latest_client_app_tag == "v2.7.9"
        # The unmatched newest release is never recorded as tracked latest.
        assert fake.tracking_updates == ["v2.7.9"]
        warnings = " ".join(str(call) for call in mock_logger.warning.call_args_list)
        assert "v2.7.10" in warnings

    def test_processing_run_without_success_leaves_tracking_unchanged(
        self, orchestrator
    ):
        """A processing run whose only release is skipped must not move tracking."""
        fake = FakeSelectedAssetsDownloader()
        only = _release("v2.7.10")
        fake.releases = [only]
        fake.selected_by_tag = {"v2.7.10": []}
        fake.unmatched_by_tag = {"v2.7.10": "no asset matched"}
        orchestrator.client_app_downloader = fake

        with patch.object(orchestrator, "_manage_prerelease_tracking"):
            orchestrator._process_client_app_downloads()
            orchestrator.update_version_tracking()

        assert orchestrator.client_app_run_processed is True
        assert orchestrator.latest_client_app_tag is None
        assert fake.tracking_updates == []

    def test_unmatched_selection_with_fallback_assets_downloads_and_counts_success(
        self, orchestrator
    ):
        """Non-empty selection despite unmatched patterns: warn, download, succeed."""
        fake = FakeSelectedAssetsDownloader()
        only = _release("v2.7.10")
        fake.releases = [only]
        fake.selected_by_tag = {"v2.7.10": list(only.assets)}
        fake.unmatched_by_tag = {
            "v2.7.10": "pattern 'rak4631' unmatched; universal fallback matched"
        }
        orchestrator.client_app_downloader = fake

        with patch("fetchtastic.download.orchestrator.logger") as mock_logger:
            orchestrator._process_client_app_downloads()

        assert fake.downloaded_tags == ["v2.7.10"]
        assert orchestrator.latest_client_app_tag == "v2.7.10"
        assert fake.pointer_updates == ["v2.7.10"]
        assert mock_logger.warning.called

    def test_download_client_app_release_warns_but_downloads_on_fallback(
        self, orchestrator
    ):
        """_download_client_app_release: unmatched + fallback still downloads."""
        fake = FakeSelectedAssetsDownloader()
        release = _release("v2.7.10")
        fake.selected_by_tag = {"v2.7.10": list(release.assets)}
        fake.unmatched_by_tag = {"v2.7.10": "unmatched specific patterns"}
        orchestrator.client_app_downloader = fake

        with patch("fetchtastic.download.orchestrator.logger") as mock_logger:
            assert orchestrator._download_client_app_release(release) is True

        assert fake.downloaded_tags == ["v2.7.10"]
        assert mock_logger.warning.called

    def test_download_client_app_release_fails_on_empty_unmatched_selection(
        self, orchestrator
    ):
        """_download_client_app_release: empty selection + unmatched fails."""
        fake = FakeSelectedAssetsDownloader()
        release = _release("v2.7.10")
        fake.selected_by_tag = {"v2.7.10": []}
        fake.unmatched_by_tag = {"v2.7.10": "no asset matched"}
        orchestrator.client_app_downloader = fake

        with patch("fetchtastic.download.orchestrator.logger") as mock_logger:
            assert orchestrator._download_client_app_release(release) is False

        assert fake.downloaded_tags == []
        assert mock_logger.warning.called

    def test_prerelease_with_empty_unmatched_selection_is_skipped(self, orchestrator):
        """Prerelease selection failure: warn, skip, never tracked as success."""
        fake = FakeSelectedAssetsDownloader()
        stable = _release("v2.7.9")
        fake.releases = [stable]
        fake.selected_by_tag = {"v2.7.9": list(stable.assets)}
        fake.complete_tags = {"v2.7.9"}
        prerelease = _release("v2.7.10-beta.1", prerelease=True)
        fake.prereleases = [prerelease]
        fake.prerelease_tags = {"v2.7.10-beta.1"}
        fake.newer_prerelease_tags = {"v2.7.10-beta.1"}
        fake.selected_by_tag["v2.7.10-beta.1"] = []
        fake.unmatched_by_tag["v2.7.10-beta.1"] = "no prerelease asset matched"
        orchestrator.client_app_downloader = fake

        with patch("fetchtastic.download.orchestrator.logger") as mock_logger:
            orchestrator._process_client_app_downloads()

        assert fake.downloaded_tags == []
        assert fake.prerelease_tracking_updates == []
        assert fake.pointer_updates == ["v2.7.9"]
        warnings = " ".join(str(call) for call in mock_logger.warning.call_args_list)
        assert "v2.7.10-beta.1" in warnings

    def test_mock_downloader_without_class_api_keeps_legacy_selection(
        self, orchestrator
    ):
        """Mock-based downloaders keep the get_assets/should_download_asset path."""
        downloader = Mock()
        release = _release("v2.7.10")
        downloader.get_releases.return_value = [release]
        downloader.update_release_history.return_value = {}
        downloader.format_release_log_suffix.return_value = ""
        downloader.get_assets.return_value = list(release.assets)
        downloader.should_download_asset.return_value = True
        downloader.is_release_complete.return_value = False
        downloader.handle_prereleases.return_value = []
        download_result = DownloadResult(success=True, release_tag="v2.7.10")
        downloader.download_app.return_value = download_result
        orchestrator.client_app_downloader = downloader

        with patch("fetchtastic.download.orchestrator.logger") as mock_logger:
            orchestrator._process_client_app_downloads()

        downloader.download_app.assert_called_once()
        assert downloader.get_selected_assets.called is False
        assert downloader.describe_unmatched_client_app_selection.called is False
        assert mock_logger.warning.called is False


class TestLatestClientAppTracking:
    """Run-scoped latest successful stable release tracking."""

    def test_get_latest_versions_selects_semantic_max_stable(self, orchestrator):
        """Display picks semantic max stable regardless of API list order."""
        orchestrator.client_app_releases = [
            Release(tag_name="v2.7.9", prerelease=False),
            Release(tag_name="v2.7.10", prerelease=False),
        ]
        orchestrator.firmware_downloader = Mock()
        orchestrator.firmware_downloader.get_latest_release_tag.return_value = None

        versions = orchestrator.get_latest_versions()

        assert versions["client_app"] == "v2.7.10"

    def test_get_latest_versions_semantic_max_unsorted_head_loses(self, orchestrator):
        """Order independence: an older list head must not hide the newest tag."""
        orchestrator.client_app_releases = [
            Release(tag_name="v2.6.5", prerelease=False),
            Release(tag_name="v2.7.10", prerelease=False),
            Release(tag_name="v2.7.9", prerelease=False),
        ]
        orchestrator.firmware_downloader = Mock()
        orchestrator.firmware_downloader.get_latest_release_tag.return_value = None

        assert orchestrator.get_latest_versions()["client_app"] == "v2.7.10"

    def test_update_version_tracking_direct_call_uses_semantic_max(self, orchestrator):
        """Without a run-scoped outcome, tracking falls back to semantic max."""
        orchestrator.client_app_releases = [
            Release(tag_name="v2.7.9", prerelease=False),
            Release(tag_name="v2.7.10", prerelease=False),
        ]
        orchestrator.client_app_downloader = Mock()
        with patch.object(orchestrator, "_manage_prerelease_tracking"):
            orchestrator.update_version_tracking()

        orchestrator.client_app_downloader.update_latest_release_tag.assert_called_once_with(
            "v2.7.10"
        )

    def test_skipped_latest_release_does_not_overwrite_tracking(self, orchestrator):
        """Mock path: processing ran, nothing succeeded, tracking unchanged."""
        downloader = Mock()
        releases = [
            Release(tag_name="v2.7.10", prerelease=False),
            Release(tag_name="v2.7.9", prerelease=False),
        ]
        downloader.get_releases.return_value = releases
        downloader.get_assets.return_value = []
        downloader.handle_prereleases.return_value = []
        orchestrator.client_app_downloader = downloader

        with patch.object(orchestrator, "_manage_prerelease_tracking"):
            orchestrator._process_client_app_downloads()
            orchestrator.update_version_tracking()

        assert orchestrator.client_app_run_processed is True
        assert orchestrator.latest_client_app_tag is None
        downloader.update_latest_release_tag.assert_not_called()

    def test_completed_older_release_becomes_tracked_latest(self, orchestrator):
        """Semantic max over completed releases beats list order and failures."""
        downloader = Mock()
        newer = _release("v2.7.10")
        mid = _release("v2.6.0")
        older = _release("v2.5.0")
        downloader.get_releases.return_value = [newer, older, mid]
        downloader.get_assets.side_effect = lambda release: release.assets
        downloader.should_download_asset.return_value = True
        downloader.is_release_complete.side_effect = (
            lambda release: release is not newer
        )
        downloader.handle_prereleases.return_value = []
        orchestrator.client_app_downloader = downloader

        with (
            patch.object(
                orchestrator, "_download_client_app_release", return_value=False
            ) as dl,
            patch.object(orchestrator, "_manage_prerelease_tracking"),
        ):
            orchestrator._process_client_app_downloads()
            orchestrator.update_version_tracking()

        dl.assert_called_once_with(newer)
        assert orchestrator.latest_client_app_tag == "v2.6.0"
        downloader.update_latest_pointer_for_release.assert_called_once_with(mid)
        downloader.update_latest_release_tag.assert_called_once_with("v2.6.0")

    def test_run_scoped_latest_records_this_run_download(self, orchestrator):
        """A successful download in this run becomes the run-scoped latest."""
        fake = FakeSelectedAssetsDownloader()
        release = _release("v2.7.10")
        fake.releases = [release]
        fake.selected_by_tag = {"v2.7.10": list(release.assets)}
        orchestrator.client_app_downloader = fake

        orchestrator._process_client_app_downloads()

        assert orchestrator.latest_client_app_tag == "v2.7.10"
        assert orchestrator.client_app_run_processed is True
        assert fake.tracking_updates == []  # only update_version_tracking records

    def test_run_download_pipeline_resets_client_app_tracking_state(self, orchestrator):
        """Run-scoped tracking state is cleared at the start of a new run."""
        orchestrator.latest_client_app_tag = "v2.7.10"
        orchestrator.client_app_run_processed = True
        with (
            patch.object(orchestrator, "_process_firmware_downloads"),
            patch.object(orchestrator, "_process_bootloaders"),
            patch.object(orchestrator, "_process_client_app_downloads"),
            patch.object(orchestrator, "_enhance_download_results_with_metadata"),
            patch.object(orchestrator, "_retry_failed_downloads"),
            patch.object(orchestrator, "_finalize_nightly_transaction_if_complete"),
            patch.object(orchestrator, "_finalize_bootloaders_if_complete"),
            patch.object(orchestrator, "_log_download_summary"),
        ):
            orchestrator.run_download_pipeline()

        assert orchestrator.latest_client_app_tag is None
        assert orchestrator.client_app_run_processed is False


class TestPrereleaseBackfillIsolation:
    """Backfilled older prerelease tags download/track but are not reported."""

    @staticmethod
    def _setup_backfill_scenario(orchestrator, fake):
        stable = _release("v2.7.9")
        fake.releases = [stable]
        fake.selected_by_tag = {"v2.7.9": list(stable.assets)}
        fake.complete_tags = {"v2.7.9"}
        older_pr = _release("v2.7.9-beta.1", prerelease=True, assets=("old.apk",))
        newer_pr = _release("v2.7.10-beta.1", prerelease=True, assets=("new.apk",))
        fake.prereleases = [older_pr, newer_pr]
        fake.prerelease_tags = {"v2.7.9-beta.1", "v2.7.10-beta.1"}
        # The older tag is already tracked; the newer one is a fresh download.
        fake.newer_prerelease_tags = {"v2.7.10-beta.1"}
        fake.selected_by_tag["v2.7.9-beta.1"] = list(older_pr.assets)
        fake.selected_by_tag["v2.7.10-beta.1"] = list(newer_pr.assets)
        orchestrator.client_app_downloader = fake

    def test_backfill_results_are_flagged_and_both_tags_track(self, orchestrator):
        """Backfill downloads + tracking unchanged; only the flag is added."""
        fake = FakeSelectedAssetsDownloader()
        self._setup_backfill_scenario(orchestrator, fake)

        orchestrator._process_client_app_downloads()

        assert fake.downloaded_tags == ["v2.7.9-beta.1", "v2.7.10-beta.1"]
        assert fake.prerelease_tracking_updates == [
            "v2.7.9-beta.1",
            "v2.7.10-beta.1",
        ]
        by_tag = {r.release_tag: r for r in orchestrator.download_results}
        assert by_tag["v2.7.9-beta.1"].is_backfill is True
        assert by_tag["v2.7.10-beta.1"].is_backfill is False

    def test_backfilled_older_tag_not_in_report_but_newer_tag_is(self, orchestrator):
        """Regression: backfill downloads/tracks but stays out of report lists."""
        fake = FakeSelectedAssetsDownloader()
        self._setup_backfill_scenario(orchestrator, fake)
        orchestrator._process_client_app_downloads()

        integration = DownloadCLIIntegration()
        integration.orchestrator = orchestrator
        integration.client_app_downloader = fake
        fake.version_manager = VersionManager()
        report = integration._collect_download_report(
            orchestrator.download_results,
            {"current": "v2.7.9", "prerelease": "v2.7.9-beta.1"},
        )

        # Backfill results still count as downloads of this run…
        assert "v2.7.9-beta.1" in [r.release_tag for r in orchestrator.download_results]
        # …and tracking still happened…
        assert "v2.7.9-beta.1" in fake.prerelease_tracking_updates
        # …but only the newly tracked/newer tag reaches report/notification lists.
        assert report.downloaded_client_app_prereleases == ["v2.7.10-beta.1"]
        assert "v2.7.9-beta.1" not in report.new_client_app_versions
        assert report.new_client_app_versions == ["v2.7.10-beta.1"]

    def test_report_keeps_results_without_backfill_attribute(self, orchestrator):
        """Consumers passing legacy result objects without the flag are unaffected."""
        legacy = SimpleNamespace(
            release_tag="v2.7.11-beta.1",
            file_type=FILE_TYPE_CLIENT_APP_PRERELEASE,
            was_skipped=False,
        )
        orchestrator.client_app_releases = []
        integration = DownloadCLIIntegration()
        integration.orchestrator = orchestrator

        report = integration._collect_download_report([legacy])

        assert report.downloaded_client_app_prereleases == ["v2.7.11-beta.1"]


def test_finalize_after_retry_updates_stable_tracking(orchestrator):
    """A retry-completed newer stable release becomes the tracked outcome."""
    fake = FakeSelectedAssetsDownloader()
    newer = _release("v2.7.10", assets=("app-foss-universal-release.apk",))
    older = _release("v2.7.9", assets=("app-foss-universal-release.apk",))
    fake.releases = [newer, older]
    fake.selected_by_tag = {
        "v2.7.10": list(newer.assets),
        "v2.7.9": list(older.assets),
    }
    fake.complete_tags = {"v2.7.9"}

    def _download(release, _asset):
        fake.downloaded_tags.append(release.tag_name)
        if release.tag_name == "v2.7.10":
            return DownloadResult(
                success=False,
                release_tag=release.tag_name,
                file_type=FILE_TYPE_CLIENT_APP,
                error_message="temporary failure",
                download_url="https://example.invalid/newer.apk",
                file_path="/tmp/newer.apk",
                is_retryable=True,
            )
        return DownloadResult(
            success=True,
            release_tag=release.tag_name,
            file_path="/tmp/older.apk",
            file_type=FILE_TYPE_CLIENT_APP,
        )

    fake.download_app = _download
    orchestrator.client_app_downloader = fake
    orchestrator._process_client_app_downloads()
    assert orchestrator.latest_client_app_tag == "v2.7.9"

    fake.complete_tags.add("v2.7.10")
    orchestrator._finalize_client_app_tracking_after_retry()

    assert orchestrator.latest_client_app_tag == "v2.7.10"
    assert fake.pointer_updates == ["v2.7.9", "v2.7.10"]


def test_stable_candidates_use_retention_order(tmp_path):
    """Download candidates use the same semantic order as retention."""
    asset = SimpleNamespace(name="app-foss-universal-release.apk")
    lower = Release(tag_name="v2.7.9", prerelease=False, assets=[asset])
    higher = Release(tag_name="v2.7.10", prerelease=False, assets=[asset])
    orch = DownloadOrchestrator(
        {
            "DOWNLOAD_DIR": str(tmp_path / "downloads"),
            "SAVE_CLIENT_APPS": True,
            "APP_VERSIONS_TO_KEEP": 1,
            "SELECTED_APP_ASSETS": ["app-foss-universal-release.apk"],
        }
    )
    downloader = orch.client_app_downloader
    downloader.get_releases = Mock(return_value=[lower, higher])
    downloader.update_release_history = Mock(return_value={})
    downloader.handle_prereleases = Mock(return_value=[])
    downloader.ensure_release_notes = Mock()
    downloader.format_release_log_suffix = Mock(return_value="")
    downloader.is_release_complete = Mock(return_value=False)
    downloader.update_latest_pointer_for_release = Mock(return_value=True)

    with patch.object(
        orch, "_download_client_app_release", return_value=True
    ) as download:
        orch._process_client_app_downloads()

    download.assert_called_once_with(higher)
    assert orch.latest_client_app_tag == "v2.7.10"


def test_backfill_baseline_unchanged_by_earlier_backfills(tmp_path, mocker):
    """Earlier backfill writes cannot lower the baseline for later tags."""
    orch = DownloadOrchestrator(
        {
            "DOWNLOAD_DIR": str(tmp_path / "downloads"),
            "SAVE_CLIENT_APPS": True,
            "APP_VERSIONS_TO_KEEP": 2,
            "CHECK_APP_PRERELEASES": True,
            "SELECTED_APP_ASSETS": ["app-foss-universal-release.apk"],
        }
    )
    downloader = orch.client_app_downloader
    tracking_file = Path(downloader.get_prerelease_tracking_file())
    tracking_file.parent.mkdir(parents=True, exist_ok=True)
    tracking_file.write_text(
        json.dumps({"latest_version": "v2.8.0-open.2"}), encoding="utf-8"
    )
    asset = SimpleNamespace(
        name="app-foss-universal-release.apk",
        download_url="https://example.invalid/app.apk",
        size=4,
    )
    closed = Release(
        tag_name="v2.8.0-closed.8",
        prerelease=True,
        published_at="2026-02-10T00:00:00Z",
        assets=[asset],
    )
    opened = Release(
        tag_name="v2.8.0-open.1",
        prerelease=True,
        published_at="2026-02-05T00:00:00Z",
        assets=[asset],
    )
    mocker.patch.object(downloader, "get_releases", return_value=[closed, opened])
    mocker.patch.object(downloader, "handle_prereleases", return_value=[closed, opened])
    mocker.patch.object(downloader, "update_release_history", return_value={})
    mocker.patch.object(downloader, "ensure_release_notes")
    mocker.patch.object(downloader, "format_release_log_suffix", return_value="")
    mocker.patch.object(downloader, "is_release_complete", return_value=False)
    mocker.patch.object(
        downloader,
        "download_app",
        side_effect=lambda release, _asset: DownloadResult(
            success=True,
            release_tag=release.tag_name,
            file_type=FILE_TYPE_CLIENT_APP_PRERELEASE,
            file_path="/tmp/app.apk",
            was_skipped=False,
        ),
    )
    mocker.patch.object(
        downloader, "update_latest_pointer_for_release", return_value=True
    )

    orch._process_client_app_downloads()

    by_tag = {result.release_tag: result for result in orch.download_results}
    assert by_tag["v2.8.0-closed.8"].is_backfill is True
    assert by_tag["v2.8.0-open.1"].is_backfill is True
    assert (
        json.loads(tracking_file.read_text(encoding="utf-8"))["latest_version"]
        == "v2.8.0-open.2"
    )


def test_first_run_without_prerelease_baseline_marks_all_active_new(tmp_path, mocker):
    """An absent baseline stays absent while classifying the first-run tags."""
    orch = DownloadOrchestrator(
        {
            "DOWNLOAD_DIR": str(tmp_path / "downloads"),
            "SAVE_CLIENT_APPS": True,
            "APP_VERSIONS_TO_KEEP": 2,
            "CHECK_APP_PRERELEASES": True,
            "SELECTED_APP_ASSETS": ["app-foss-universal-release.apk"],
        }
    )
    downloader = orch.client_app_downloader
    asset = SimpleNamespace(
        name="app-foss-universal-release.apk",
        download_url="https://example.invalid/app.apk",
        size=4,
    )
    open2 = Release(
        tag_name="v2.8.0-open.2",
        prerelease=True,
        published_at="2026-02-10T00:00:00Z",
        assets=[asset],
    )
    open1 = Release(
        tag_name="v2.8.0-open.1",
        prerelease=True,
        published_at="2026-02-05T00:00:00Z",
        assets=[asset],
    )
    mocker.patch.object(downloader, "get_releases", return_value=[open2, open1])
    mocker.patch.object(downloader, "handle_prereleases", return_value=[open2, open1])
    mocker.patch.object(downloader, "update_release_history", return_value={})
    mocker.patch.object(downloader, "ensure_release_notes")
    mocker.patch.object(downloader, "format_release_log_suffix", return_value="")
    mocker.patch.object(downloader, "is_release_complete", return_value=False)
    mocker.patch.object(
        downloader,
        "download_app",
        side_effect=lambda release, _asset: DownloadResult(
            success=True,
            release_tag=release.tag_name,
            file_type=FILE_TYPE_CLIENT_APP_PRERELEASE,
            file_path="/tmp/app.apk",
            was_skipped=False,
        ),
    )
    mocker.patch.object(
        downloader, "update_latest_pointer_for_release", return_value=True
    )

    orch._process_client_app_downloads()

    by_tag = {result.release_tag: result for result in orch.download_results}
    assert by_tag["v2.8.0-open.2"].is_backfill is False
    assert by_tag["v2.8.0-open.1"].is_backfill is False
