"""
Download Pipeline Orchestrator

This module implements the orchestration layer that coordinates multiple
downloaders in a single fetchtastic download run.
"""

import json
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

import requests  # type: ignore[import-untyped]
from packaging.version import Version

from fetchtastic.client_app_config import normalize_client_app_config
from fetchtastic.constants import (
    ANDROID_FILE_TYPES,
    APKS_DIR_NAME,
    CLIENT_APP_FILE_TYPES,
    DEFAULT_APP_VERSIONS_TO_KEEP,
    DEFAULT_CHECK_BOOTLOADERS,
    DEFAULT_CHECK_FIRMWARE_NIGHTLIES,
    DEFAULT_FILTER_REVOKED_RELEASES,
    DEFAULT_FIRMWARE_VERSIONS_TO_KEEP,
    DEFAULT_KEEP_LAST_BETA,
    DEFAULT_PRERELEASE_COMMITS_TO_FETCH,
    DESKTOP_FILE_TYPES,
    ERROR_TYPE_RETRY_FAILURE,
    ERROR_TYPE_REVOKED_RELEASE,
    ERROR_TYPE_UNKNOWN,
    EXECUTABLE_PERMISSIONS,
    FILE_TYPE_ANDROID_PRERELEASE,
    FILE_TYPE_APP_SNAPSHOT,
    FILE_TYPE_BOOTLOADER,
    FILE_TYPE_CLIENT_APP,
    FILE_TYPE_CLIENT_APP_PRERELEASE,
    FILE_TYPE_DESKTOP,
    FILE_TYPE_DESKTOP_PRERELEASE,
    FILE_TYPE_FIRMWARE,
    FILE_TYPE_FIRMWARE_MANIFEST,
    FILE_TYPE_FIRMWARE_NIGHTLY,
    FILE_TYPE_FIRMWARE_PRERELEASE,
    FILE_TYPE_FIRMWARE_PRERELEASE_REPO,
    FILE_TYPE_REPOSITORY,
    FILE_TYPE_UNKNOWN,
    FIRMWARE_DIR_NAME,
    FIRMWARE_DIR_PREFIX,
    FIRMWARE_MANIFEST_EXTENSION,
    FIRMWARE_PRERELEASES_DIR_NAME,
    LATEST_FIRMWARE_NIGHTLY_JSON_FILE,
    LATEST_POINTER_NAME,
    MAX_RETRY_DELAY,
    RELEASE_SCAN_COUNT,
    REPO_DOWNLOADS_DIR,
    NightlyRunState,
)
from fetchtastic.log_utils import logger
from fetchtastic.setup_config import is_termux
from fetchtastic.utils import cleanup_legacy_hash_sidecars, coerce_bool

from .base import BaseDownloader
from .bootloader import (
    BootloaderDownloader,
    BootloaderPlan,
    BootloaderRunState,
)
from .cache import CacheManager, parse_iso_datetime_utc
from .client_app import (
    MeshtasticClientAppDownloader,
    _is_client_app_prerelease_by_name,
    is_client_app_asset_name,
    is_client_app_prerelease_tag,
    is_snapshot_tag,
)
from .files import _safe_rmtree
from .firmware import FirmwareReleaseDownloader
from .interfaces import Asset, DownloadResult, Release
from .prerelease_history import PrereleaseHistoryManager
from .run_lock import RunLock, RunLockAcquireResult, get_run_lock_path
from .version import VersionManager, is_prerelease_directory

_STABLE_CLIENT_APP_RESULT_TYPES = (
    CLIENT_APP_FILE_TYPES | ANDROID_FILE_TYPES | DESKTOP_FILE_TYPES
) - {
    FILE_TYPE_CLIENT_APP_PRERELEASE,
    FILE_TYPE_ANDROID_PRERELEASE,
    FILE_TYPE_DESKTOP_PRERELEASE,
}


def is_connected_to_wifi() -> bool:
    """
    Determine whether the device is connected to a Wi-Fi network.

    On non-Termux platforms this function assumes connectivity and returns `true`. On Termux it examines the output of the Termux Wi-Fi API and returns `true` only when the API reports a supplicant state of "COMPLETED" and a non-empty IP address; any command, parsing, or execution error results in `false`.

    Returns:
        `true` if the device is (or is assumed to be) connected to Wi-Fi, `false` otherwise.
    """
    if not is_termux():
        return True

    try:
        process = subprocess.run(
            ["termux-wifi-connectioninfo"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if process.returncode != 0:
            error_message = process.stderr.strip()
            logger.warning(
                f"termux-wifi-connectioninfo command failed with exit code {process.returncode}: {error_message}"
            )
            return False

        output = process.stdout.strip()
        if not output:
            return False

        data = json.loads(output)
        if not isinstance(data, dict):
            return False
        raw_supplicant_state = data.get("supplicant_state", "")
        raw_ip_address = data.get("ip", "")
        supplicant_state = (
            raw_supplicant_state if isinstance(raw_supplicant_state, str) else ""
        )
        ip_address = raw_ip_address if isinstance(raw_ip_address, str) else ""
        return supplicant_state == "COMPLETED" and ip_address != ""
    except json.JSONDecodeError as e:
        logger.warning(f"Error decoding JSON from termux-wifi-connectioninfo: {e}")
        return False
    except FileNotFoundError:
        logger.warning(
            "termux-wifi-connectioninfo command not found. Is Termux:API installed and configured?"
        )
        return False
    except (OSError, subprocess.SubprocessError) as e:
        logger.warning(
            f"Unexpected error checking Wi-Fi connection: {e}", exc_info=True
        )
        return False


class DownloadOrchestrator:
    """
    Orchestrates the download pipeline for multiple artifact types.

    This class coordinates:
    - Multiple downloaders (Client App, Firmware, etc.)
    - Release fetching and filtering
    - Download execution and retry logic
    - Result aggregation and reporting
    - Error handling and recovery
    """

    def __init__(self, config: Dict[str, Any]):
        """
        Create a DownloadOrchestrator configured to run the download pipeline.

        Initializes version, prerelease history, and cache managers; instantiates client app and firmware downloaders with the provided cache manager; and prepares result lists and in-run release caches.

        Parameters:
            config (Dict[str, Any]): Configuration mapping used by the orchestrator and its downloaders (controls behavior such as keep counts, prerelease handling, retry settings, extraction/exclude patterns, etc.).
        """
        self.config = normalize_client_app_config(config)
        self.version_manager = VersionManager()
        self.prerelease_manager = PrereleaseHistoryManager()
        self.cache_manager = CacheManager()

        # Initialize downloaders
        self.client_app_downloader: MeshtasticClientAppDownloader = (
            MeshtasticClientAppDownloader(self.config, self.cache_manager)
        )
        self.firmware_downloader: FirmwareReleaseDownloader = FirmwareReleaseDownloader(
            self.config, self.cache_manager
        )
        self.bootloader_downloader: BootloaderDownloader = BootloaderDownloader(
            self.config, self.cache_manager
        )

        # Track results
        self.download_results: List[DownloadResult] = []
        self.failed_downloads: List[DownloadResult] = []

        # Cache releases to avoid redundant API calls within a single run
        # None => complete/unbounded fetch; int => fetched with a limit (partial cache)
        self._client_app_releases_fetch_limit: Optional[int] = None
        self.client_app_releases: Optional[List[Release]] = None
        self._firmware_releases_fetch_limit: Optional[int] = None
        self.firmware_releases: Optional[List[Release]] = None
        self.firmware_release_history: Optional[Dict[str, Any]] = None
        # Single-run only: cleared after _log_prerelease_summary()
        self.firmware_prerelease_summary: Optional[Dict[str, Any]] = None
        self.latest_available_firmware_prerelease_dir: Optional[str] = None
        # Run-scoped availability state. False means no availability-aware prerelease
        # scan has completed yet; True means latest_available_firmware_prerelease_dir
        # is authoritative for this run, including an explicit None (none available).
        self.firmware_prerelease_availability_checked = False
        # Run-scoped nightly build-id: set after successful nightly processing.
        self.latest_firmware_nightly_build_id: Optional[str] = None
        # Run-scoped nightly transaction state. Reported outcomes are derived
        # from this rather than from per-asset results so only a fully
        # finalized transaction (all assets valid AND tracking persisted) is
        # surfaced as a download; attempted-but-incomplete transactions
        # suppress the generic up-to-date log/NTFY.
        self.nightly_run_state: NightlyRunState = NightlyRunState.UNCHECKED
        # Run-scoped pending nightly transaction: populated when a nightly build
        # downloads but cannot finalize (failure or tracking pending). The
        # post-retry reconciliation finalizes it exactly once when every
        # selected asset is successful and on-disk complete.
        self._pending_nightly_build_id: Optional[str] = None
        self._pending_nightly_entries: List[Dict[str, Any]] = []
        # Run-scoped bootloader state: the opt-in nRF52 bootloader source
        # reports through these the same way nightlies report through the
        # nightly transaction state.
        self.latest_bootloader_tag: Optional[str] = None
        self.bootloader_run_state: BootloaderRunState = BootloaderRunState.UNCHECKED
        self._pending_bootloader_plan: Optional[BootloaderPlan] = None
        # Run-scoped selected set: reset at start of _process_firmware_downloads()
        self.firmware_releases_selected: Optional[List[Release]] = None
        self._client_app_downloads_processed = False
        # Run-scoped client-app tracking outcome: the latest stable release
        # that is either already complete on disk or fully downloaded this
        # run. ``client_app_run_processed`` records that a client-app
        # processing run happened so update_version_tracking() can leave
        # existing tracking untouched when the run had no successful stable
        # release (a skipped, unmatched release is never a latest release).
        self.latest_client_app_tag: Optional[str] = None
        self.client_app_run_processed: bool = False
        # Stable releases whose selected assets were evaluated this run; used
        # after the retry stage to finalize the run-scoped tracking outcome.
        self._client_app_stable_releases_for_run: List[Release] = []
        self.wifi_skipped: bool = False
        self.available_new_firmware_versions: List[str] = []
        self.available_new_client_app_versions: List[str] = []
        # Run-scoped: True when a stable release fetch (firmware or client app)
        # failed during this run. A failed check is a distinct state from
        # "nothing new" and must suppress the generic up-to-date log/NTFY.
        self.release_check_failed: bool = False
        # Run-scoped: True when this run was skipped because another
        # fetchtastic process holds the cross-process run lock.
        self.pipeline_lock_skipped: bool = False
        # Cross-process run lock while a pipeline run is active (None otherwise).
        self._run_lock: Optional["RunLock"] = None

    def _is_client_app_prerelease_release(self, release: Release) -> bool:
        """Classify client app prereleases without depending on wrapper mocks."""
        tag_name = getattr(release, "tag_name", "")
        if is_snapshot_tag(tag_name):
            return False
        return (
            getattr(release, "prerelease", False) is True
            or is_client_app_prerelease_tag(tag_name)
            or self.version_manager.is_prerelease_version(tag_name) is True
            or _is_client_app_prerelease_by_name(tag_name)
        )

    def _is_client_app_stable_release(self, release: Release) -> bool:
        """Return True only for genuine stable client app releases (not snapshot/prerelease)."""
        tag_name = getattr(release, "tag_name", "")
        if is_snapshot_tag(tag_name):
            return False
        return not self._is_client_app_prerelease_release(release)

    def _client_app_downloader_class_provides(self, method_name: str) -> bool:
        """
        Return whether the downloader's *class* defines ``method_name``.

        The check deliberately targets the class instead of the instance so an
        unconfigured Mock (which fabricates any attribute) cannot enable the
        new selection API; Mock-based orchestrator tests keep their legacy
        ``get_assets``/``should_download_asset`` behavior until the real
        downloader class ships the methods.
        """
        return callable(getattr(type(self.client_app_downloader), method_name, None))

    def _get_selected_client_app_assets(self, release: Release) -> List[Asset]:
        """
        Return the assets selected for download from a client app release.

        Prefers the downloader's own ``get_selected_assets`` when its class
        provides it and otherwise falls back to the legacy
        ``get_assets`` + ``should_download_asset`` filtering.
        """
        if self._client_app_downloader_class_provides("get_selected_assets"):
            return list(self.client_app_downloader.get_selected_assets(release))
        return [
            asset
            for asset in self.client_app_downloader.get_assets(release)
            if self.client_app_downloader.should_download_asset(asset.name)
        ]

    def _describe_unmatched_client_app_selection(
        self, release: Release
    ) -> Optional[str]:
        """
        Describe unmatched client app selection patterns for a release, when supported.

        Returns:
            Optional[str]: The downloader's unmatched-selection description, or None when its class does not provide ``describe_unmatched_client_app_selection`` or every selected pattern matched.
        """
        if not self._client_app_downloader_class_provides(
            "describe_unmatched_client_app_selection"
        ):
            return None
        description = (
            self.client_app_downloader.describe_unmatched_client_app_selection(release)
        )
        return description or None

    def run_download_pipeline(
        self,
    ) -> Tuple[List[DownloadResult], List[DownloadResult]]:
        """
        Orchestrates discovery, downloading, retrying, and summary reporting for all configured artifact types.

        The whole pipeline is serialized by an advisory cross-process run lock
        (a rendezvous file in the user's private state directory, scoped by
        download directory via :func:`get_run_lock_path`) so overlapping
        invocations cannot interleave destructive nightly steps. When a live
        holder owns the lock, this run is skipped: no downloads are attempted,
        no state changes, ``pipeline_lock_skipped`` is set for the summary, and
        empty result lists are returned.

        Returns:
            Tuple[List[DownloadResult], List[DownloadResult]]: A tuple (successful_results, failed_results) where `successful_results` is the list of completed DownloadResult entries and `failed_results` is the list of DownloadResult entries that remain failed after retry attempts.
        """
        start_time = time.time()
        # Result lists are run-scoped like the flags below: without the reset,
        # a second run on a reused orchestrator would aggregate the previous
        # run's results (double-counted summaries, and a stale non-skipped
        # nightly result flipping an all-skipped run into
        # FINALIZED_WITH_DOWNLOAD with a duplicate notification).
        self.download_results = []
        self.failed_downloads = []
        self.wifi_skipped = False
        self.latest_available_firmware_prerelease_dir = None
        self.firmware_prerelease_availability_checked = False
        self.latest_firmware_nightly_build_id = None
        self.nightly_run_state = NightlyRunState.UNCHECKED
        self._pending_nightly_build_id = None
        self._pending_nightly_entries = []
        self.latest_bootloader_tag = None
        self.bootloader_run_state = BootloaderRunState.UNCHECKED
        self._pending_bootloader_plan = None
        self.available_new_firmware_versions = []
        self.available_new_client_app_versions = []
        self._client_app_downloads_processed = False
        self.latest_client_app_tag = None
        self.client_app_run_processed = False
        self._client_app_stable_releases_for_run = []
        self.release_check_failed = False
        self.pipeline_lock_skipped = False

        lock_result = self._acquire_run_lock()
        if lock_result is RunLockAcquireResult.CONTENDED:
            logger.warning(
                "Another fetchtastic download run is active (%s); skipping this "
                "run to avoid racing its downloads and cleanup.",
                (
                    self._run_lock.describe_holder()
                    if self._run_lock is not None
                    else "unknown holder"
                ),
            )
            self.pipeline_lock_skipped = True
            return [], []
        if lock_result is RunLockAcquireResult.UNAVAILABLE:
            logger.warning(
                "Cross-process run lock is unavailable; proceeding unlocked. "
                "Avoid overlapping fetchtastic runs for this invocation."
            )

        try:
            self._run_download_pipeline_locked(start_time)
        finally:
            self._release_run_lock()

        return self.download_results, self.failed_downloads

    def _run_download_pipeline_locked(self, start_time: float) -> None:
        """Pipeline body executed while the run lock is held."""
        logger.info("Starting download pipeline...")
        logger.debug(
            "Execution context: cwd=%s, python=%s, fetchtastic=%s",
            os.getcwd(),
            sys.executable,
            shutil.which("fetchtastic"),
        )

        if is_termux() and self.config.get("WIFI_ONLY", False):
            if not is_connected_to_wifi():
                logger.warning("Not connected to Wi-Fi. Skipping all downloads.")
                self.wifi_skipped = True
                self._discover_available_versions_when_wifi_skipped()
                return

        cleanup_legacy_hash_sidecars(self.config.get("DOWNLOAD_DIR", ""))

        # Process firmware downloads
        self._process_firmware_downloads()

        # Opt-in nRF52 bootloader downloads (separate source, default off).
        # Independent from firmware stable/prerelease/nightly: a bootloader
        # error is caught inside _process_bootloaders and cannot break them.
        self._process_bootloaders()

        self._process_client_app_downloads()

        # Legacy parity: Repository downloads are handled separately through the interactive
        # "repo browse" command and are not part of the automatic download pipeline.

        # Enhance results with metadata before retry
        self._enhance_download_results_with_metadata()

        # Retry failed downloads
        self._retry_failed_downloads()
        self._finalize_client_app_tracking_after_retry()

        # Finalize any in-flight firmware-nightly transaction now that retries
        # have run. No-op unless a nightly build is pending finalization.
        self._finalize_nightly_transaction_if_complete()

        # Finalize any in-flight bootloader transaction on the same terms.
        self._finalize_bootloaders_if_complete()

        # Log summary
        self._log_download_summary(start_time)

    def _process_bootloaders(self) -> None:
        """
        Process opt-in nRF52 bootloader downloads.

        When ``CHECK_BOOTLOADERS`` is disabled (the default) this method
        returns without touching the network or the filesystem. When enabled
        it fetches and validates the maintenance manifest, maps the user's
        firmware target selection through the manifest tables, and downloads
        the UF2 + BLE DFU assets for every supported, unambiguously mapped
        target. Tracking, latest pointer, and keep-1 cleanup advance only
        after every planned asset is verified on disk.
        """
        if not coerce_bool(
            self.config.get("CHECK_BOOTLOADERS", DEFAULT_CHECK_BOOTLOADERS),
            DEFAULT_CHECK_BOOTLOADERS,
        ):
            return
        try:
            plan = self.bootloader_downloader.build_bootloader_plan()
        except (
            requests.RequestException,
            OSError,
            ValueError,
            TypeError,
            KeyError,
        ) as e:
            logger.error(f"Error preparing the bootloader plan: {e}", exc_info=True)
            self.bootloader_run_state = BootloaderRunState.CHECK_FAILED
            return

        if not plan.targets:
            for pattern, reason in plan.skipped:
                logger.info("Bootloader target %s skipped: %s", pattern, reason)
            logger.warning(
                "No firmware targets map to bootloader assets; nothing to "
                "download. Bootloader targets come from the firmware file "
                "selection and must appear in the manifest's supported "
                "targets."
            )
            self.bootloader_run_state = BootloaderRunState.UNCHECKED
            return
        for pattern, reason in plan.skipped:
            logger.info("Bootloader target %s skipped: %s", pattern, reason)

        if not self.bootloader_downloader.should_process_bootloaders(plan):
            logger.info("Bootloader release %s is up to date.", plan.tag)
            if not self.bootloader_downloader.record_managed_release(plan):
                logger.error(
                    "Bootloader ownership record could not be persisted; maintenance deferred"
                )
                self.bootloader_run_state = BootloaderRunState.INCOMPLETE
                return
            self._run_bootloader_maintenance(plan)
            self.bootloader_run_state = BootloaderRunState.MAINTENANCE
            self.latest_bootloader_tag = plan.tag
            return

        logger.info("Downloading nRF52 bootloader release %s", plan.tag)
        all_success = True
        seen_assets: set[str] = set()
        for target_plan in plan.targets:
            for asset in target_plan.assets:
                if asset.name in seen_assets:
                    continue
                seen_assets.add(asset.name)
                result = self.bootloader_downloader.download_bootloader_asset(
                    plan.tag, asset
                )
                self._handle_download_result(result, "bootloader")
                if not result.success:
                    all_success = False

        if not all_success:
            logger.warning(
                "Bootloader release %s has failed assets; tracking, latest "
                "pointer, and cleanup deferred",
                plan.tag,
            )
            self._pending_bootloader_plan = plan
            self.bootloader_run_state = BootloaderRunState.INCOMPLETE
            return

        self._finalize_bootloader_transaction(plan)

    def _finalize_bootloader_transaction(self, plan: BootloaderPlan) -> None:
        """
        Finalize a bootloader transaction exactly once: persist tracking,
        refresh the latest pointer, and run keep-1 cleanup. Only called when
        every planned asset is verified on disk.
        """
        if not self.bootloader_downloader.verify_plan(plan):
            logger.warning(
                "Bootloader release %s no longer verifies; finalization deferred",
                plan.tag,
            )
            self._pending_bootloader_plan = plan
            self.bootloader_run_state = BootloaderRunState.INCOMPLETE
            return
        if not self.bootloader_downloader.record_managed_release(
            plan
        ) or not self.bootloader_downloader.update_bootloader_tracking(plan.tag):
            logger.error(
                "Bootloader release %s could not persist tracking; latest "
                "pointer and cleanup deferred",
                plan.tag,
            )
            self._pending_bootloader_plan = plan
            self.bootloader_run_state = BootloaderRunState.INCOMPLETE
            return
        self._pending_bootloader_plan = None
        self._run_bootloader_maintenance(plan)
        self.bootloader_run_state = BootloaderRunState.FINALIZED
        self.latest_bootloader_tag = plan.tag

    def _run_bootloader_maintenance(self, plan: BootloaderPlan) -> None:
        """Best-effort retention cleanup and latest-pointer repair."""
        try:
            self.bootloader_downloader.cleanup_superseded_bootloaders(plan.tag)
        except (OSError, ValueError) as exc:
            logger.warning("Bootloader retention cleanup failed: %s", exc)
        try:
            self.bootloader_downloader.update_latest_pointer_for_bootloaders(plan.tag)
        except (OSError, ValueError) as exc:
            logger.warning("Bootloader latest pointer repair failed: %s", exc)

    def _finalize_bootloaders_if_complete(self) -> None:
        """
        Post-retry reconciliation for the in-flight bootloader transaction.

        Finalizes exactly once when every planned asset URL is in the run's
        success set; otherwise leaves the pending plan in place.
        """
        plan = self._pending_bootloader_plan
        if plan is None:
            return
        planned_urls = {
            asset.url for target_plan in plan.targets for asset in target_plan.assets
        }
        successful_urls = {
            str(result.download_url)
            for result in self.download_results
            if result.success and result.file_type == FILE_TYPE_BOOTLOADER
        }
        if not planned_urls or not planned_urls.issubset(successful_urls):
            return
        self._finalize_bootloader_transaction(plan)

    def get_latest_bootloader_tag(self) -> Optional[str]:
        """Return the tracked bootloader release tag, or None when untracked."""
        return self.bootloader_downloader.get_bootloader_tracking_tag()

    def _acquire_run_lock(self) -> RunLockAcquireResult:
        """Acquire the run lock, distinguishing contention from unavailability.

        No configured ``DOWNLOAD_DIR`` is equivalent to running unlocked and
        therefore returns ``ACQUIRED`` with no lock object. A genuine locking
        failure returns ``UNAVAILABLE`` so the pipeline can preserve the
        documented best-effort fallback instead of reporting false contention.
        The rendezvous file lives in the user's private state directory
        (scoped by download directory), not in ``DOWNLOAD_DIR`` itself:
        download directories on Android shared storage do not support
        ``flock``, which made the lock permanently unavailable on Termux.
        """
        self._run_lock = None
        download_dir = self.config.get("DOWNLOAD_DIR")
        if not isinstance(download_dir, str) or not download_dir.strip():
            return RunLockAcquireResult.ACQUIRED
        lock = RunLock(get_run_lock_path(download_dir))
        result = lock.acquire()
        if result in {
            RunLockAcquireResult.ACQUIRED,
            RunLockAcquireResult.CONTENDED,
        }:
            # Keep the object on contention so the skip warning can describe
            # the holder. Unavailable locks are not owned and need no release.
            self._run_lock = lock
        return result

    def _release_run_lock(self) -> None:
        if self._run_lock is not None:
            self._run_lock.release()
            self._run_lock = None

    @contextmanager
    def maintenance_lock(self):
        """Serialize post-download cleanup/tracking with another run."""
        result = self._acquire_run_lock()
        if result is RunLockAcquireResult.CONTENDED:
            holder = (
                self._run_lock.describe_holder()
                if self._run_lock is not None
                else "unknown holder"
            )
            self._release_run_lock()
            logger.warning(
                "Another fetchtastic download run is active (%s); skipping "
                "cleanup and tracking maintenance.",
                holder,
            )
            yield False
            return
        if result is RunLockAcquireResult.UNAVAILABLE:
            logger.warning(
                "Cross-process run lock is unavailable; proceeding unlocked. "
                "Avoid overlapping fetchtastic runs for this invocation."
            )
        try:
            yield True
        finally:
            self._release_run_lock()

    def _discover_available_versions_when_wifi_skipped(self) -> None:
        self._discover_available_firmware_versions_when_wifi_skipped()
        self._discover_available_client_app_versions_when_wifi_skipped()

    def _discover_available_firmware_versions_when_wifi_skipped(self) -> None:
        try:
            if not self.config.get("SAVE_FIRMWARE", False):
                return

            keep_last_beta = self.config.get("KEEP_LAST_BETA", DEFAULT_KEEP_LAST_BETA)
            keep_limit = self._get_firmware_keep_limit()
            filter_revoked = self.config.get(
                "FILTER_REVOKED_RELEASES", DEFAULT_FILTER_REVOKED_RELEASES
            )
            fetch_limit = (
                max(keep_limit, RELEASE_SCAN_COUNT) if keep_last_beta else keep_limit
            )
            if filter_revoked and fetch_limit > 0:
                fetch_limit += RELEASE_SCAN_COUNT
            fetch_limit = min(100, fetch_limit if fetch_limit >= 0 else 0)

            firmware_releases = self._ensure_firmware_releases(limit=fetch_limit)
            if not firmware_releases:
                return

            (
                releases_for_processing,
                firmware_releases,
                fetch_limit,
            ) = self.firmware_downloader.collect_non_revoked_releases(
                initial_releases=firmware_releases,
                target_count=keep_limit,
                current_fetch_limit=fetch_limit,
            )
            # collect_non_revoked_releases may perform one or more expansion
            # fetches after the initial _ensure_releases call. Propagate a
            # failure from those fetches too; otherwise a revoked-heavy initial
            # page followed by an outage can still be reported as up to date.
            if getattr(self.firmware_downloader, "last_releases_fetch_failed", False):
                self.release_check_failed = True
            self.firmware_releases = firmware_releases

            stable_releases = [
                r for r in releases_for_processing[:keep_limit] if not r.prerelease
            ]
            tracked_tag = self.firmware_downloader.get_latest_release_tag()
            new_versions: List[str] = []
            for release in stable_releases:
                if (
                    tracked_tag is None
                    or self.version_manager.compare_versions(
                        release.tag_name, tracked_tag
                    )
                    > 0
                ):
                    new_versions.append(release.tag_name)
            self.available_new_firmware_versions = list(dict.fromkeys(new_versions))
        except (requests.RequestException, OSError, ValueError, TypeError) as e:
            logger.debug(
                "Error discovering available firmware versions during Wi-Fi skip: %s",
                e,
                exc_info=True,
            )

    def _discover_available_client_app_versions_when_wifi_skipped(self) -> None:
        try:
            if not self.config.get("SAVE_CLIENT_APPS", False):
                return

            raw_keep = self.config.get(
                "APP_VERSIONS_TO_KEEP", DEFAULT_APP_VERSIONS_TO_KEEP
            )
            try:
                keep_count = max(0, int(raw_keep))
            except (TypeError, ValueError):
                keep_count = DEFAULT_APP_VERSIONS_TO_KEEP
            app_releases = self._ensure_client_app_releases()
            stable_releases = [
                r for r in app_releases if self._is_client_app_stable_release(r)
            ]
            keep_count = min(keep_count, len(stable_releases))
            releases_in_window = stable_releases[:keep_count]
            tracked_tag = self.client_app_downloader.get_latest_release_tag()
            new_versions: List[str] = []
            for release in releases_in_window:
                if (
                    tracked_tag is None
                    or self.version_manager.compare_versions(
                        release.tag_name, tracked_tag
                    )
                    > 0
                ):
                    new_versions.append(release.tag_name)
            self.available_new_client_app_versions = list(dict.fromkeys(new_versions))
        except (requests.RequestException, OSError, ValueError, TypeError) as e:
            logger.debug(
                "Error discovering available client app versions during Wi-Fi skip: %s",
                e,
                exc_info=True,
            )

    def _process_client_app_downloads(self) -> None:
        """Coordinate discovery and retrieval of selected client app assets."""
        if self._client_app_downloads_processed:
            logger.debug(
                "Client app downloads already processed for this run; skipping"
            )
            return
        self._client_app_downloads_processed = True
        self._client_app_stable_releases_for_run = []
        try:
            if not self.config.get("SAVE_CLIENT_APPS", False):
                logger.info("Client app downloads are disabled in configuration")
                return

            # A client-app processing run happened: update_version_tracking()
            # must follow the run-scoped outcome instead of release list order.
            self.client_app_run_processed = True
            self.client_app_downloader.migrate_legacy_layout()
            snapshots_enabled = coerce_bool(
                self.config.get("CHECK_APP_SNAPSHOTS", False)
            )
            if (
                not snapshots_enabled
                and self.client_app_downloader.has_local_snapshot_builds()
            ):
                logger.info(
                    "Client app snapshot downloads are disabled; existing app/snapshots "
                    "builds will not refresh. Run 'fetchtastic setup app' to enable them."
                )

            logger.info("Scanning client app releases")
            app_releases = self._ensure_client_app_releases()
            if not app_releases:
                if self.release_check_failed:
                    logger.warning(
                        "Client app release check failed; cannot verify client "
                        "app assets this run"
                    )
                else:
                    logger.info("No client app releases found")
                if snapshots_enabled:
                    self._process_client_app_snapshots()
                return

            self.client_app_downloader.update_release_history(app_releases)
            raw_keep_count = self.config.get(
                "APP_VERSIONS_TO_KEEP", DEFAULT_APP_VERSIONS_TO_KEEP
            )
            try:
                keep_count = max(0, int(raw_keep_count))
            except (TypeError, ValueError):
                logger.warning(
                    "Invalid APP_VERSIONS_TO_KEEP value %r, using default %s",
                    raw_keep_count,
                    DEFAULT_APP_VERSIONS_TO_KEEP,
                )
                keep_count = int(DEFAULT_APP_VERSIONS_TO_KEEP)
            stable_releases = [
                r for r in app_releases if self._is_client_app_stable_release(r)
            ]
            if self._client_app_downloader_class_provides("get_stable_releases_sorted"):
                stable_candidates = (
                    self.client_app_downloader.get_stable_releases_sorted(app_releases)
                )
            else:
                stable_candidates = stable_releases
            releases_to_process = []
            for release in stable_candidates[:keep_count]:
                if not self._get_selected_client_app_assets(release):
                    unmatched_selection = self._describe_unmatched_client_app_selection(
                        release
                    )
                    if unmatched_selection:
                        logger.warning(
                            "Client app selection failure for release %s: %s; "
                            "skipping release",
                            release.tag_name,
                            unmatched_selection,
                        )
                    continue
                releases_to_process.append(release)
            self._client_app_stable_releases_for_run = list(releases_to_process)

            for release in releases_to_process:
                self.client_app_downloader.ensure_release_notes(release)
                suffix = self.client_app_downloader.format_release_log_suffix(release)
                logger.info(f"Checking {release.tag_name}{suffix}…")

            completion_states = self._check_releases_complete(
                releases_to_process, self.client_app_downloader.is_release_complete
            )
            releases_to_download = []
            successful_stable_releases: list[Release] = []
            for release, is_complete in zip(
                releases_to_process, completion_states, strict=True
            ):
                if is_complete:
                    successful_stable_releases.append(release)
                    logger.debug(
                        f"Release {release.tag_name} already exists and is complete"
                    )
                else:
                    releases_to_download.append(release)

            any_app_downloaded = False
            real_release_downloaded = False
            if releases_to_download:
                for release in releases_to_download:
                    logger.info(f"Downloading client app release {release.tag_name}")
                    if self._download_client_app_release(release):
                        any_app_downloaded = True
                        real_release_downloaded = True
                        successful_stable_releases.append(release)

            update_pointer = getattr(
                self.client_app_downloader,
                "update_latest_pointer_for_release",
                None,
            )
            latest_successful_stable = self._select_latest_successful_release(
                successful_stable_releases
            )
            if latest_successful_stable is not None:
                # Run-scoped outcome for update_version_tracking(): only a
                # completed or fully downloaded stable release may advance
                # tracking.
                self.latest_client_app_tag = latest_successful_stable.tag_name
                if callable(update_pointer):
                    update_pointer(latest_successful_stable)

            logger.info("Checking for client app prereleases...")
            prereleases = self.client_app_downloader.handle_prereleases(app_releases)
            prerelease_baseline = self._get_tracked_prerelease_tag(
                self.client_app_downloader
            )
            successful_prereleases: list[Release] = []
            for prerelease in prereleases:
                is_newer = self._is_prerelease_newer_than_baseline(
                    prerelease.tag_name, prerelease_baseline
                )
                selected_assets = self._get_selected_client_app_assets(prerelease)
                unmatched_selection = self._describe_unmatched_client_app_selection(
                    prerelease
                )
                if not selected_assets:
                    if unmatched_selection:
                        logger.warning(
                            "Client app selection failure for prerelease %s: %s",
                            prerelease.tag_name,
                            unmatched_selection,
                        )
                    else:
                        logger.debug(
                            "Skipping client app prerelease %s because no selected assets matched",
                            prerelease.tag_name,
                        )
                    continue
                if unmatched_selection:
                    logger.warning(
                        "Client app selection failure for prerelease %s: %s",
                        prerelease.tag_name,
                        unmatched_selection,
                    )
                if not is_newer:
                    needs_backfill = not self.client_app_downloader.is_release_complete(
                        prerelease
                    )
                    if needs_backfill:
                        logger.info(
                            "Backfilling client app prerelease %s to include newly selected assets",
                            prerelease.tag_name,
                        )
                    else:
                        logger.debug(
                            "Client app prerelease %s is retained and already tracked; no download needed",
                            prerelease.tag_name,
                        )
                        successful_prereleases.append(prerelease)
                        continue

                self.client_app_downloader.ensure_release_notes(prerelease)
                # Reaching the download path with ``is_newer`` False means this
                # is a backfill of an older, already-tracked prerelease: flag
                # the results so reporting keeps the tag out of notification
                # content while the download itself still counts.
                is_backfill = not is_newer
                prerelease_results: list[DownloadResult] = []
                for asset in selected_assets:
                    result = self.client_app_downloader.download_app(prerelease, asset)
                    if is_backfill:
                        result.is_backfill = True
                    if result.success and not result.was_skipped:
                        any_app_downloaded = True
                    prerelease_results.append(result)
                    self._handle_download_result(
                        result,
                        getattr(
                            self,
                            "_client_app_prerelease_type",
                            FILE_TYPE_CLIENT_APP_PRERELEASE,
                        ),
                    )
                if prerelease_results and all(
                    result.success for result in prerelease_results
                ):
                    successful_prereleases.append(prerelease)
                    if any(
                        not getattr(r, "was_skipped", False) for r in prerelease_results
                    ):
                        real_release_downloaded = True
                    if not self.client_app_downloader.update_prerelease_tracking(
                        prerelease.tag_name
                    ):
                        logger.warning(
                            "Failed to update client app prerelease tracking for %s",
                            prerelease.tag_name,
                        )

            update_pointer = getattr(
                self.client_app_downloader,
                "update_latest_pointer_for_release",
                None,
            )
            latest_successful_prerelease = self._select_latest_successful_release(
                successful_prereleases
            )
            if latest_successful_prerelease is not None and callable(update_pointer):
                update_pointer(latest_successful_prerelease)

            if (
                self.config.get(
                    "CHECK_APP_PRERELEASES",
                    self.config.get("CHECK_PRERELEASES", False),
                )
                and app_releases
                and not prereleases
            ):
                logger.info("No new client app prereleases to download")

            # Prune old snapshot dirs when a new stable release or prerelease
            # actually downloads at least one new asset.  Multiple snapshots
            # accumulate across commits; they are cleaned up once a real
            # release/prerelease ships.
            if real_release_downloaded:
                self.client_app_downloader.cleanup_superseded_snapshots()

            if snapshots_enabled:
                any_app_downloaded = (
                    self._process_client_app_snapshots() or any_app_downloaded
                )

            if (
                not any_app_downloaded
                and not releases_to_download
                and not self.failed_downloads
                and not self.release_check_failed
            ):
                logger.info("All client app assets are up to date.")

        except (requests.RequestException, OSError, ValueError, TypeError) as e:
            self.release_check_failed = True
            logger.error(f"Error processing client app downloads: {e}", exc_info=True)

    def _process_client_app_snapshots(self) -> bool:
        """Check the rolling channel independently of ordinary releases."""
        downloader = self.client_app_downloader
        logger.info("Checking for client app snapshot builds...")
        release = downloader.fetch_snapshot_release()
        if downloader.last_snapshot_fetch_failed:
            self.release_check_failed = True
            return False
        handled = downloader.handle_snapshots(release)
        if handled is None:
            logger.debug("No snapshot release with stamped client app assets found")
            return False
        version_code = downloader.get_snapshot_version_code(handled)
        if version_code is None:
            self.release_check_failed = True
            logger.warning(
                "Cannot verify snapshot release with invalid or mixed versionCodes"
            )
            return False
        if not downloader.should_process_snapshot(handled, version_code):
            logger.debug("Snapshot build %s is up to date", version_code)
            return False
        assets = downloader.get_selected_snapshot_assets(handled)
        if not assets:
            logger.info(
                "No selected assets match snapshot build %s; skipping", version_code
            )
            return False
        logger.info("Downloading snapshot build %s", version_code)
        results = []
        for asset in assets:
            result = downloader.download_snapshot_asset(handled, asset, version_code)
            self._handle_download_result(result, FILE_TYPE_APP_SNAPSHOT)
            results.append(result)
        # Track only complete selections; snapshot-only runs preserve retention behavior.
        if all(result.success for result in results):
            if not downloader.update_snapshot_tracking(
                version_code, downloader.extract_snapshot_commit_sha(handled)
            ):
                self.release_check_failed = True
                logger.warning(
                    "Failed to update snapshot tracking for %s", version_code
                )
        else:
            logger.warning(
                "Snapshot %s has failed assets; tracking and cleanup deferred",
                version_code,
            )
        return any(result.success and not result.was_skipped for result in results)

    def _get_tracked_prerelease_tag(self, downloader: Any) -> Optional[str]:
        """
        Best-effort retrieval of a downloader's currently tracked prerelease tag.

        Returns:
            Optional[str]: Tracked prerelease tag string when available, else None.
        """
        getter = getattr(downloader, "get_current_tracked_prerelease_tag", None)
        if not callable(getter):
            return None
        try:
            tracked = getter()
        except (OSError, ValueError, TypeError):
            return None
        return tracked if isinstance(tracked, str) and tracked else None

    def _is_prerelease_newer_than_baseline(
        self,
        prerelease_tag: str,
        baseline_tag: Optional[str],
    ) -> bool:
        """Classify a prerelease against the pre-run tracking baseline."""
        if self._client_app_downloader_class_provides("is_prerelease_newer_than"):
            return bool(
                self.client_app_downloader.is_prerelease_newer_than(
                    prerelease_tag, baseline_tag
                )
            )
        return bool(
            self.client_app_downloader.should_download_prerelease(prerelease_tag)
        )

    def _ensure_client_app_releases(self, limit: Optional[int] = None) -> List[Release]:
        """Return cached client app releases, fetching them once when needed."""
        releases = self._ensure_releases(
            downloader=self.client_app_downloader,
            releases_attr="client_app_releases",
            fetch_limit_attr="_client_app_releases_fetch_limit",
            limit=limit,
        )
        return releases

    def _ensure_releases(
        self,
        downloader: Union[
            MeshtasticClientAppDownloader,
            FirmwareReleaseDownloader,
        ],
        releases_attr: str,
        fetch_limit_attr: str,
        limit: Optional[int] = None,
    ) -> List[Release]:
        """
        Generic helper to fetch and cache releases with partial cache detection.

        Parameters:
            downloader: The downloader instance to use for fetching releases.
            releases_attr (str): Attribute name on self that holds the cached releases list.
            fetch_limit_attr (str): Attribute name on self that holds the fetch limit used for caching.
            limit (Optional[int]): Maximum number of releases to fetch; if releases are already cached with a smaller limit and the requested limit is larger or None (unbounded), refetches to ensure a complete result set.

        Returns:
            List[Release]: The cached or newly fetched list of releases.
        """
        if limit == 0:
            return []

        current_releases = getattr(self, releases_attr)
        current_fetch_limit = getattr(self, fetch_limit_attr)

        should_fetch = current_releases is None or (
            current_fetch_limit is not None
            and (limit is None or limit > current_fetch_limit)
        )

        if should_fetch:
            new_releases = downloader.get_releases(limit=limit) or []
            if getattr(downloader, "last_releases_fetch_failed", False):
                # A failed fetch is not "no releases": record it so the
                # summary suppresses the generic up-to-date outcome.
                self.release_check_failed = True
            setattr(self, releases_attr, new_releases)
            setattr(self, fetch_limit_attr, limit)
            return new_releases

        cached = current_releases or []
        if limit is None:
            return cached
        return cached[: max(0, limit)]

    def _ensure_firmware_releases(self, limit: Optional[int] = None) -> List[Release]:
        """
        Ensure firmware releases are fetched (if needed) and return the cached list.

        Parameters:
            limit (Optional[int]): Maximum number of releases to fetch when loading from the downloader; if None or larger than a previously fetched limit, the method may refetch to satisfy the requested amount.

        Returns:
            List[Release]: The cached list of firmware releases (may be empty).
        """
        return self._ensure_releases(
            downloader=self.firmware_downloader,
            releases_attr="firmware_releases",
            fetch_limit_attr="_firmware_releases_fetch_limit",
            limit=limit,
        )

    def _get_release_check_workers(self) -> int:
        """
        Return the number of worker threads to use when checking release completeness.

        Reads `MAX_PARALLEL_RELEASE_CHECKS` from configuration and falls back to 4.
        Values below 1 or invalid values are clamped/fallback to safe defaults.

        Returns:
            int: Positive worker count for parallel release completeness checks.
        """
        raw_workers = self.config.get("MAX_PARALLEL_RELEASE_CHECKS", 4)
        try:
            return max(1, int(raw_workers))
        except (TypeError, ValueError):
            logger.debug(
                "Invalid MAX_PARALLEL_RELEASE_CHECKS value %r; using default 4",
                raw_workers,
            )
            return 4

    def _check_releases_complete(
        self, releases: List[Release], checker: Callable[[Release], bool]
    ) -> List[bool]:
        """
        Check completeness of each release and return flags in the same order as the input.

        Uses bounded thread parallelism when more than one release to reduce wall-clock time for I/O-heavy checks.

        Parameters:
            releases (List[Release]): Releases to evaluate.
            checker (Callable[[Release], bool]): Callable that returns `True` if a release is complete, `False` otherwise.

        Returns:
            List[bool]: A list where each element is `True` if the corresponding release is complete, `False` otherwise, aligned with `releases`.
        """
        if not releases:
            return []

        def _safe_check(r: Release) -> bool:
            try:
                return checker(r)
            except Exception:  # noqa: BLE001
                logger.debug(
                    "Release check failed for %s; treating as incomplete",
                    r.tag_name,
                    exc_info=True,
                )
                return False

        worker_count = min(len(releases), self._get_release_check_workers())
        if worker_count <= 1:
            return [_safe_check(release) for release in releases]

        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            futures = [executor.submit(_safe_check, r) for r in releases]
            return [f.result() for f in futures]

    def _process_firmware_downloads(self) -> None:
        """
        Ensure configured firmware releases and repository prereleases are present locally and remove unmanaged prerelease directories.

        Scans firmware releases according to retention and filtering settings, downloads missing release assets and repository prerelease firmware for the selected latest release, records each outcome in the orchestrator's result lists, and prunes prerelease subdirectories that do not match the managed naming and versioning conventions.

        The stable/prerelease stage and the nightly stage are independent: a
        stable discovery error or empty stable list cannot suppress nightly,
        and a nightly error cannot break stable. Nightly is invoked exactly
        once via ``finally`` so early returns inside the stable stage still
        reach it; firmware must be enabled (``SAVE_FIRMWARE``) for nightly to
        run at all.
        """
        # Reset the selected releases at the start of each run
        self.firmware_releases_selected = None
        self.latest_available_firmware_prerelease_dir = None
        self.firmware_prerelease_availability_checked = False

        if not self.config.get("SAVE_FIRMWARE", False):
            logger.info("Firmware downloads are disabled in configuration")
            return

        try:
            logger.info("Scanning Firmware releases")
            keep_last_beta = self.config.get("KEEP_LAST_BETA", DEFAULT_KEEP_LAST_BETA)
            keep_limit = self._get_firmware_keep_limit()
            filter_revoked = self.config.get(
                "FILTER_REVOKED_RELEASES", DEFAULT_FILTER_REVOKED_RELEASES
            )
            fetch_limit = (
                max(keep_limit, RELEASE_SCAN_COUNT) if keep_last_beta else keep_limit
            )
            if filter_revoked and fetch_limit > 0:
                fetch_limit += RELEASE_SCAN_COUNT
            fetch_limit = min(100, fetch_limit if fetch_limit >= 0 else 0)
            firmware_releases = self._ensure_firmware_releases(limit=fetch_limit)
            if not firmware_releases:
                if self.release_check_failed:
                    logger.warning(
                        "Firmware release check failed; cannot verify firmware "
                        "releases this run"
                    )
                else:
                    logger.info("No firmware releases found")
                return

            self.firmware_release_history = (
                self.firmware_downloader.update_release_history(
                    firmware_releases, log_summary=False
                )
            )
            latest_release = self._select_latest_release_by_version(firmware_releases)
            (
                releases_for_processing,
                firmware_releases,
                fetch_limit,
            ) = self.firmware_downloader.collect_non_revoked_releases(
                initial_releases=firmware_releases,
                target_count=keep_limit,
                current_fetch_limit=fetch_limit,
            )
            if getattr(self.firmware_downloader, "last_releases_fetch_failed", False):
                # Expansion fetches inside collect_non_revoked_releases happen
                # after _ensure_releases() recorded the initial fetch outcome.
                self.release_check_failed = True
            self.firmware_releases = firmware_releases

            releases_to_process = releases_for_processing[:keep_limit]
            if keep_last_beta:
                most_recent_beta = self.firmware_downloader.release_history_manager.find_most_recent_beta(
                    releases_for_processing
                )
                if most_recent_beta and most_recent_beta not in releases_to_process:
                    releases_to_process.append(most_recent_beta)

            for release in releases_to_process:
                suffix = self.firmware_downloader.format_release_log_suffix(release)
                logger.info(f"Checking {release.tag_name}{suffix}…")

            completion_states = self._check_releases_complete(
                releases_to_process, self.firmware_downloader.is_release_complete
            )
            releases_to_download = []
            successful_firmware_releases: list[Release] = []
            any_firmware_downloaded = False
            for release, is_complete in zip(
                releases_to_process, completion_states, strict=True
            ):
                if is_complete:
                    self.firmware_downloader.ensure_release_notes(release)

                    # Re-check extraction for complete releases: the user may have changed
                    # EXTRACT_PATTERNS, or previously extracted files may be missing.
                    zips_needing_extraction = (
                        self.firmware_downloader.get_zips_needing_extraction(release)
                    )
                    if zips_needing_extraction:
                        extract_patterns = self._get_extraction_patterns()
                        exclude_patterns = self._get_exclude_patterns()
                        for asset in zips_needing_extraction:
                            logger.info(
                                "Re-extracting %s from %s (patterns changed or files missing)",
                                asset.name,
                                release.tag_name,
                            )
                            extract_result = self.firmware_downloader.extract_firmware(
                                release, asset, extract_patterns, exclude_patterns
                            )
                            self._handle_download_result(
                                extract_result, "firmware_extraction"
                            )
                            if extract_result.success and not getattr(
                                extract_result, "was_skipped", False
                            ):
                                any_firmware_downloaded = True

                    unmatched_selection = (
                        self.firmware_downloader.describe_unmatched_firmware_selection(
                            release
                        )
                    )
                    if unmatched_selection:
                        logger.warning(
                            "Firmware selection failure for release %s: %s",
                            release.tag_name,
                            unmatched_selection,
                        )
                        logger.debug(
                            "Skipping firmware release %s as latest candidate because selected firmware patterns are unmatched",
                            release.tag_name,
                        )
                    elif self._has_selected_non_manifest_firmware_asset(release):
                        successful_firmware_releases.append(release)
                    else:
                        logger.debug(
                            "Skipping firmware release %s as latest candidate because no selected non-manifest firmware assets matched",
                            release.tag_name,
                        )
                    logger.debug(
                        f"Release {release.tag_name} already exists and is complete"
                    )
                else:
                    releases_to_download.append(release)

            if releases_to_download:
                for release in releases_to_download:
                    logger.info(f"Downloading firmware release {release.tag_name}")
                    self.firmware_downloader.ensure_release_notes(release)
                    if self._download_firmware_release(release):
                        any_firmware_downloaded = True
                        if (
                            self._has_selected_non_manifest_firmware_asset(release)
                            and self.firmware_downloader.describe_unmatched_firmware_selection(
                                release
                            )
                            is None
                        ):
                            successful_firmware_releases.append(release)

            update_pointer = getattr(
                self.firmware_downloader,
                "update_latest_pointer_for_release",
                None,
            )
            latest_successful_firmware = self._select_latest_successful_release(
                successful_firmware_releases
            )
            if latest_successful_firmware is not None and callable(update_pointer):
                update_pointer(latest_successful_firmware)

            if latest_release:
                (
                    successes,
                    failures,
                    active_dir,
                    prerelease_summary,
                ) = self.firmware_downloader.download_repo_prerelease_firmware(
                    latest_release.tag_name, force_refresh=False
                )
                self.firmware_prerelease_availability_checked = coerce_bool(
                    self.config.get(
                        "CHECK_FIRMWARE_PRERELEASES",
                        self.config.get("CHECK_PRERELEASES", False),
                    )
                )
                self.latest_available_firmware_prerelease_dir = active_dir
                if prerelease_summary:
                    self.firmware_prerelease_summary = prerelease_summary
                for result in successes:
                    if not result.was_skipped:
                        any_firmware_downloaded = True
                    self._handle_download_result(
                        result, FILE_TYPE_FIRMWARE_PRERELEASE_REPO
                    )
                for result in failures:
                    self._handle_download_result(
                        result, FILE_TYPE_FIRMWARE_PRERELEASE_REPO
                    )

            # Stable-only up-to-date indicator. Scoped to releases (not
            # nightlies) so it cannot contradict a nightly finalize/fail/incomplete.
            # Suppressed when any asset in the run failed so the log never
            # claims "up to date" alongside recorded failures.
            if (
                not any_firmware_downloaded
                and not releases_to_download
                and not (self.failed_downloads)
            ):
                logger.info("All Firmware releases are up to date.")

            # Remove prerelease directories whose version is <= the latest
            # release to prevent accumulation of old prereleases.
            if latest_release:
                self.firmware_downloader.cleanup_superseded_prereleases(
                    latest_release.tag_name
                )

            # Clean up prerelease directory
            prerelease_dir = (
                Path(self.firmware_downloader.download_dir)
                / FIRMWARE_DIR_NAME
                / FIRMWARE_PRERELEASES_DIR_NAME
            )
            if prerelease_dir.exists():
                for item in prerelease_dir.iterdir():
                    if item.is_symlink():
                        if item.name == LATEST_POINTER_NAME:
                            logger.debug(
                                "Skipping expected symlink in prerelease folder: %s",
                                item.name,
                            )
                        else:
                            logger.warning(
                                "Skipping symlink in prerelease folder: %s", item.name
                            )
                        continue
                    if not item.is_dir():
                        continue

                    # Only remove directories that are clearly Fetchtastic-managed prerelease
                    # directories (firmware prefix + parseable version). This prevents accidental
                    # deletion of user-created directories under the prerelease folder.
                    if not item.name.startswith(FIRMWARE_DIR_PREFIX):
                        continue
                    suffix = item.name[len(FIRMWARE_DIR_PREFIX) :]
                    if self.version_manager.get_release_tuple(suffix) is None:
                        logger.warning(
                            "Skipping unexpected directory in prerelease folder: %s",
                            item.name,
                        )
                        continue

                    # A prerelease directory should contain a hash; if it doesn't, it's likely a
                    # stable release directory misplaced into the prerelease folder.
                    if not is_prerelease_directory(item.name):
                        logger.warning(
                            "Removing unexpected directory from prerelease folder: %s",
                            item.name,
                        )
                        if not _safe_rmtree(str(item), str(prerelease_dir), item.name):
                            logger.warning(
                                "Failed to safely remove directory: %s", item.name
                            )

            # Store the actual selected releases for accurate summary reporting
            self.firmware_releases_selected = list(releases_to_process)

        except (requests.RequestException, OSError, ValueError, TypeError) as e:
            logger.error(f"Error processing firmware downloads: {e}", exc_info=True)
        finally:
            # Opt-in rolling firmware-nightly builds (separate source,
            # transactional). Invoked exactly once via finally so a stable
            # discovery error, empty stable list, or early return cannot
            # suppress nightly, and a nightly error (caught inside the method)
            # cannot break already-completed stable work.
            self._process_firmware_nightlies()

    def _process_firmware_nightlies(self) -> None:
        """
        Process opt-in rolling firmware-nightly builds transactionally.

        When ``CHECK_FIRMWARE_NIGHTLIES`` is disabled (the default) this method
        returns without touching the network.  When enabled it fetches the
        firmware-nightly listing, parses the build-id, and — only when the
        build should be processed — downloads every selected asset.

        Tracking, latest-pointer, cleanup, and the run-scoped build-id are
        advanced **only after all selected assets download successfully AND
        tracking is persisted**.  Any failure defers all four so the next run
        can retry the same build from a clean state.

        When assets fail but are eligible for retry, the pending build-id and
        selected entries are stashed in ``_pending_nightly_*`` so that
        :meth:`_finalize_nightly_transaction_if_complete` can finalize the
        transaction exactly once after the retry phase, subject to the same
        all-assets-complete + tracking-succeeded conditions.

        Selection is computed exactly once, immediately after the build-id is
        parsed, and reused for processing, retry, finalization, and
        maintenance. An empty selection (no ``EXTRACT_PATTERNS`` configured,
        none match, all excluded, or only directories/symlinks present) fails
        closed as ``CHECK_FAILED`` BEFORE ``should_process_nightly`` /
        maintenance run. A tracked-but-empty/nonmatching build therefore never
        reports ``MAINTENANCE_ONLY``: there is no valid set to reconcile.

        State mapping:
          - source fetch error / malformed listing / ambiguous generation
            → ``CHECK_FAILED`` (logged, no fake asset failure, no download
            report, suppresses up-to-date).
          - empty listing (no candidate yet) → ``UNCHECKED`` (not an error).
          - empty selection (no eligible non-release file) → ``CHECK_FAILED``
            (no MAINTENANCE_ONLY, no side effects).
          - build already tracked + complete → ``MAINTENANCE_ONLY`` after
            running retention/pointer/chmod repair (no download report).
          - all assets valid + tracking persisted + ≥1 downloaded asset →
            ``FINALIZED_WITH_DOWNLOAD``.
          - all assets valid + tracking persisted + all skipped →
            ``MAINTENANCE_ONLY`` (reconciliation, not download).
          - any asset failure or tracking failure →
            ``ATTEMPTED_INCOMPLETE``.
        """
        if not coerce_bool(
            self.config.get(
                "CHECK_FIRMWARE_NIGHTLIES", DEFAULT_CHECK_FIRMWARE_NIGHTLIES
            ),
            DEFAULT_CHECK_FIRMWARE_NIGHTLIES,
        ):
            return
        try:
            entries = self.firmware_downloader.fetch_firmware_nightlies()
            if not entries:
                # Empty-but-valid listing: no candidate published yet. Not a
                # failure — leave state as UNCHECKED.
                return
            build_id = self.firmware_downloader.get_nightly_build_id(entries)
            if not build_id:
                # Nonempty listing with no manifest: malformed generation.
                self.nightly_run_state = NightlyRunState.CHECK_FAILED
                logger.warning(
                    "Firmware-nightly listing is nonempty but has no "
                    "release-level manifest; marking check as failed"
                )
                return
            # Compute the selected set exactly once and reuse it for every
            # downstream path. An empty selection fails closed BEFORE
            # should_process / maintenance so a tracked but empty/nonmatching
            # build never reports MAINTENANCE_ONLY.
            selected = self.firmware_downloader.get_selected_nightly_assets(
                entries, build_id
            )
            if not selected:
                # Empty selection after a valid build-id means no extraction
                # patterns are configured (or none match, or all eligible
                # entries were excluded / non-file). Fail closed: do not
                # fabricate a manifest-only DownloadResult, do not advance
                # tracking/latest/cleanup, do not run maintenance on an empty
                # set, and suppress the generic up-to-date outcome. The user
                # must configure EXTRACT_PATTERNS.
                self.nightly_run_state = NightlyRunState.CHECK_FAILED
                logger.warning(
                    "Firmware-nightly build %s has no selected assets "
                    "(no EXTRACT_PATTERNS configured or none match); "
                    "configure EXTRACT_PATTERNS to select device files",
                    build_id,
                )
                return
            if not self.firmware_downloader.should_process_nightly(
                entries, build_id, selected=selected
            ):
                logger.info("Firmware-nightly build %s is up to date.", build_id)
                self._run_nightly_maintenance(build_id, entries, selected=selected)
                self.nightly_run_state = NightlyRunState.MAINTENANCE_ONLY
                return

            logger.info("Downloading firmware-nightly build %s", build_id)
            all_success = True
            for entry in selected:
                result = self.firmware_downloader.download_nightly_asset(
                    entry, build_id
                )
                self._handle_download_result(result, FILE_TYPE_FIRMWARE_NIGHTLY)
                if not result.success:
                    all_success = False

            if not all_success:
                logger.warning(
                    "Firmware-nightly build %s has failed assets; "
                    "tracking, latest pointer, and cleanup deferred",
                    build_id,
                )
                # Remember the in-flight transaction so the post-retry
                # reconciliation can finalize it if every selected asset
                # ultimately succeeds.
                self._pending_nightly_build_id = build_id
                self._pending_nightly_entries = list(selected)
                self.nightly_run_state = NightlyRunState.ATTEMPTED_INCOMPLETE
                return

            self._finalize_nightly_transaction(build_id, selected)
        except (requests.RequestException, OSError, ValueError, TypeError) as e:
            logger.error(f"Error processing firmware nightlies: {e}", exc_info=True)
            self.nightly_run_state = NightlyRunState.CHECK_FAILED

    def _finalize_nightly_transaction(
        self, build_id: str, selected: List[Dict[str, Any]]
    ) -> bool:
        """
        Finalize a nightly transaction exactly once: every selected asset must
        be successful and on-disk complete, tracking must succeed, then
        retention cleanup, the latest pointer, and the run-scoped build-id are
        advanced together. Returns True only when the whole transaction was
        finalized.

        On any failure (partial assets, wrong size, tracking failure) nothing
        is finalized and the pending transaction is cleared so the next run
        retries from a clean state.

        The run state is set to ``FINALIZED_WITH_DOWNLOAD`` only when at least
        one selected asset was genuinely downloaded (``was_skipped=False``) in
        this run. When every selected asset was already present and valid
        (all ``was_skipped=True``), the state is ``MAINTENANCE_ONLY`` — the
        transaction reconciled tracking/pointer/cleanup but no download is
        reported.
        """
        # Every selected asset must be successful AND currently on-disk valid.
        for entry in selected:
            name = entry.get("name")
            if not isinstance(name, str) or not name:
                continue
            try:
                target_path = self.firmware_downloader.get_nightly_target_path(
                    build_id, name, create=False
                )
            except ValueError as exc:
                logger.warning(
                    "Firmware-nightly build %s cannot be finalized: %s", build_id, exc
                )
                self._pending_nightly_build_id = None
                self._pending_nightly_entries = []
                self.nightly_run_state = NightlyRunState.ATTEMPTED_INCOMPLETE
                return False
            ok, reason = self.firmware_downloader._validate_nightly_asset(
                target_path,
                name,
                entry.get("size"),
                expected_md5=entry.get("expected_md5"),
            )
            if not ok:
                logger.warning(
                    "Firmware-nightly build %s not complete (%s: %s); "
                    "deferring tracking, latest pointer, and cleanup",
                    build_id,
                    name,
                    reason,
                )
                self._pending_nightly_build_id = None
                self._pending_nightly_entries = []
                self.nightly_run_state = NightlyRunState.ATTEMPTED_INCOMPLETE
                return False

        if not self.firmware_downloader.update_nightly_tracking(build_id):
            logger.warning(
                "Failed to update firmware-nightly tracking for %s; "
                "deferring latest pointer, cleanup, and run-scoped id",
                build_id,
            )
            self._pending_nightly_build_id = None
            self._pending_nightly_entries = []
            self.nightly_run_state = NightlyRunState.ATTEMPTED_INCOMPLETE
            return False

        self.firmware_downloader.cleanup_superseded_nightlies(build_id)
        self.firmware_downloader.update_latest_pointer_for_nightly(build_id)
        self.latest_firmware_nightly_build_id = build_id
        self._pending_nightly_build_id = None
        self._pending_nightly_entries = []
        logger.info("Finalized firmware-nightly build %s.", build_id)

        # Determine whether at least one asset was genuinely downloaded in
        # this run (not skipped). Only then is this a "download" outcome.
        any_downloaded = self._nightly_had_actual_download(selected)
        if any_downloaded:
            self.nightly_run_state = NightlyRunState.FINALIZED_WITH_DOWNLOAD
        else:
            self.nightly_run_state = NightlyRunState.MAINTENANCE_ONLY
        return True

    def _nightly_had_actual_download(self, selected: List[Dict[str, Any]]) -> bool:
        """Return True iff at least one nightly asset result in this run has
        ``success=True`` and ``was_skipped=False`` for a URL in ``selected``."""
        selected_urls = {
            str(entry.get("download_url") or entry.get("browser_download_url") or "")
            for entry in selected
        }
        for result in self.download_results:
            if (
                getattr(result, "file_type", None) == FILE_TYPE_FIRMWARE_NIGHTLY
                and result.success
                and not getattr(result, "was_skipped", False)
                and str(result.download_url or "") in selected_urls
            ):
                return True
        return False

    def _run_nightly_maintenance(
        self,
        build_id: str,
        entries: List[Dict[str, Any]],
        selected: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        """
        Run retention cleanup, latest-pointer repair/recreate, and executable-
        metadata repair for an already-complete nightly build. Does NOT rewrite
        tracking and does NOT report a download. Preserves a non-symlink
        ``latest`` entry.

        ``selected`` — optional precomputed selection list forwarded to
        :meth:`repair_nightly_executable_metadata` so the orchestrator reuses
        one precomputed set per run without re-reading config.
        """
        try:
            self.firmware_downloader.cleanup_superseded_nightlies(build_id)
        except (OSError, ValueError, TypeError) as exc:
            logger.warning("Nightly retention cleanup failed for %s: %s", build_id, exc)
        try:
            self.firmware_downloader.recreate_latest_pointer_for_nightly(build_id)
        except (OSError, ValueError, TypeError) as exc:
            logger.warning(
                "Nightly latest pointer repair failed for %s: %s", build_id, exc
            )
        try:
            repaired = self.firmware_downloader.repair_nightly_executable_metadata(
                build_id, entries, selected=selected
            )
            if repaired:
                logger.info(
                    "Repaired executable metadata for %d nightly .sh asset(s)",
                    repaired,
                )
        except (OSError, ValueError, TypeError) as exc:
            logger.debug(
                "Nightly executable metadata repair failed for %s: %s", build_id, exc
            )

    def _finalize_nightly_transaction_if_complete(self) -> None:
        """
        Post-retry reconciliation for the in-flight nightly transaction.

        If a nightly build was downloaded but could not be finalized before the
        retry phase, attempt finalization now. The transaction finalizes
        exactly once, only when every selected asset is successful and on-disk
        complete and tracking persists. Partial retries, wrong-size retries, or
        tracking failures finalize nothing.
        """
        build_id = self._pending_nightly_build_id
        selected = self._pending_nightly_entries
        if not build_id or not selected:
            return

        # Confirm every selected asset is now in the success set.
        successful_urls = {
            str(r.download_url)
            for r in self.download_results
            if r.success and r.file_type == FILE_TYPE_FIRMWARE_NIGHTLY
        }
        all_selected_successful = True
        for entry in selected:
            url = entry.get("download_url") or entry.get("browser_download_url")
            if not url or str(url) not in successful_urls:
                all_selected_successful = False
                break
        if not all_selected_successful:
            # Leave the pending state in place; nothing to finalize yet.
            return

        self._finalize_nightly_transaction(build_id, selected)

    def _select_latest_release_by_version(
        self, releases: List[Release]
    ) -> Optional[Release]:
        """
        Choose the release with the highest semantic version parsed from its tag name, preferring non-revoked releases when possible.

        If one or more tag names parse as semantic versions, returns the release whose parsed version is greatest. If no tag parses successfully, returns the first release in the provided list. Returns None when the input list is empty.

        Returns:
            The selected Release, the first release if no tags parse, or None if no releases were provided.
        """
        best_release: Optional[Release] = None
        best_tuple: Optional[Tuple[int, ...]] = None
        best_revoked_release: Optional[Release] = None
        best_revoked_tuple: Optional[Tuple[int, ...]] = None

        for release in releases:
            release_tuple = self.version_manager.get_release_tuple(release.tag_name)
            if release_tuple is None:
                continue
            is_revoked = self.firmware_downloader.is_release_revoked(release)
            if is_revoked:
                if best_revoked_tuple is None or release_tuple > best_revoked_tuple:
                    best_revoked_tuple = release_tuple
                    best_revoked_release = release
            else:
                if best_tuple is None or release_tuple > best_tuple:
                    best_tuple = release_tuple
                    best_release = release

        return (
            best_release or best_revoked_release or (releases[0] if releases else None)
        )

    def _select_latest_successful_release(
        self, releases: List[Release]
    ) -> Optional[Release]:
        """
        Select the latest completed release by release identity.

        Completed releases can be a mix of already-present releases and releases
        downloaded during this run. The latest pointer must be based on version
        and release metadata, not the order in which those outcomes were found.
        """
        if not releases:
            return None

        return max(releases, key=self._successful_release_sort_key)

    def _client_app_release_has_completed_results(self, release: Release) -> bool:
        """Return whether final results cover every selected asset for ``release``."""
        tag = release.tag_name
        if any(result.release_tag == tag for result in self.failed_downloads):
            return False
        try:
            selected_assets = self._get_selected_client_app_assets(release)
        except (requests.RequestException, OSError, ValueError, TypeError):
            return False
        if not selected_assets:
            return False
        successful = [
            result
            for result in self.download_results
            if result.release_tag == tag
            and result.file_type in _STABLE_CLIENT_APP_RESULT_TYPES
            and self._counts_as_completed_result(result)
        ]
        if not successful:
            return False
        selected_urls = {
            str(asset.download_url)
            for asset in selected_assets
            if getattr(asset, "download_url", None)
        }
        successful_urls = {
            str(result.download_url)
            for result in successful
            if getattr(result, "download_url", None)
        }
        if selected_urls and successful_urls:
            return selected_urls.issubset(successful_urls)
        return len(successful) >= len(selected_assets)

    def _client_app_release_is_completed(self, release: Release) -> bool:
        """Return whether a stable client app release is complete after retries."""
        try:
            complete = self.client_app_downloader.is_release_complete(release)
        except (
            AttributeError,
            requests.RequestException,
            OSError,
            ValueError,
            TypeError,
        ):
            complete = False
        if complete is True:
            return True
        return self._client_app_release_has_completed_results(release)

    def _finalize_client_app_tracking_after_retry(self) -> None:
        """Reconcile the stable tracking outcome with successful retries."""
        if (
            not self.client_app_run_processed
            or not self._client_app_stable_releases_for_run
        ):
            return
        completed = [
            release
            for release in self._client_app_stable_releases_for_run
            if self._client_app_release_is_completed(release)
        ]
        latest = self._select_latest_successful_release(completed)
        if latest is None or latest.tag_name == self.latest_client_app_tag:
            return
        self.latest_client_app_tag = latest.tag_name
        update_pointer = getattr(
            self.client_app_downloader,
            "update_latest_pointer_for_release",
            None,
        )
        if callable(update_pointer):
            update_pointer(latest)

    @staticmethod
    def _counts_as_completed_result(result: DownloadResult) -> bool:
        """Return whether a result materialized or verified a usable artifact."""
        return bool(getattr(result, "success", False)) and not (
            bool(getattr(result, "was_skipped", False))
            and getattr(result, "error_type", None) == ERROR_TYPE_REVOKED_RELEASE
        )

    def _successful_release_sort_key(self, release: Release) -> tuple[Any, ...]:
        try:
            parsed_version = self.version_manager.normalize_version(release.tag_name)
        except (AttributeError, TypeError, ValueError):
            parsed_version = None

        release_tuple = self.version_manager.get_release_tuple(release.tag_name)
        version_parts: tuple[int, ...] = ()
        if isinstance(release_tuple, tuple) and all(
            isinstance(part, int) for part in release_tuple
        ):
            version_parts = release_tuple
        elif isinstance(release_tuple, list) and all(
            isinstance(part, int) for part in release_tuple
        ):
            version_parts = tuple(release_tuple)

        max_components = 8
        normalized_version = version_parts[:max_components] + (0,) * (
            max_components - len(version_parts[:max_components])
        )
        published_dt = parse_iso_datetime_utc(getattr(release, "published_at", None))
        created_dt = parse_iso_datetime_utc(getattr(release, "created_at", None))
        timestamp_dt = published_dt or created_dt
        timestamp = timestamp_dt.timestamp() if timestamp_dt is not None else 0.0
        tag_name = str(release.tag_name or "")
        release_name = str(release.name or "")
        if isinstance(parsed_version, Version):
            return (
                2,
                parsed_version,
                timestamp,
                tag_name,
                release_name,
            )
        return (
            1 if version_parts else 0,
            *normalized_version,
            timestamp,
            tag_name,
            release_name,
        )

    def _download_client_app_release(self, release: Release) -> bool:
        """Download all selected client app assets for a release.

        Returns:
            bool: True only when at least one asset was attempted and every attempted result succeeded.
        """
        attempted_results: list[DownloadResult] = []
        try:
            selected_assets = self._get_selected_client_app_assets(release)
            unmatched_selection = self._describe_unmatched_client_app_selection(release)
            if not selected_assets:
                if unmatched_selection:
                    logger.warning(
                        "Client app selection failure for release %s: %s",
                        release.tag_name,
                        unmatched_selection,
                    )
                else:
                    logger.debug(
                        "Skipping client app release %s because no selected assets matched",
                        release.tag_name,
                    )
                return False
            if unmatched_selection:
                # Specific patterns are unmatched but a universal fallback
                # produced assets: warn and download anyway, counting success.
                logger.warning(
                    "Client app selection failure for release %s: %s",
                    release.tag_name,
                    unmatched_selection,
                )

            for asset in selected_assets:
                result = self.client_app_downloader.download_app(release, asset)
                attempted_results.append(result)
                self._handle_download_result(result, FILE_TYPE_CLIENT_APP)
        except (requests.RequestException, OSError, ValueError, TypeError) as e:
            failure = DownloadResult(
                success=False,
                release_tag=release.tag_name,
                file_type=FILE_TYPE_CLIENT_APP,
                error_message=str(e),
            )
            self._handle_download_result(failure, FILE_TYPE_CLIENT_APP)
            logger.error(
                f"Error downloading client app release {release.tag_name}: {e}"
            )
            return False
        else:
            return bool(attempted_results) and all(
                self._counts_as_completed_result(result) for result in attempted_results
            )

    def _download_firmware_release(self, release: Release) -> bool:
        """
        Download firmware assets from a release and optionally extract them based on configuration.

        If matching assets are found they are downloaded. Extraction is performed only when the
        `AUTO_EXTRACT` configuration flag is true and the release was not skipped due to being revoked.

        Parameters:
            release (Release): Firmware release whose matching assets will be downloaded and (optionally) extracted.

        Returns:
            bool: `True` only when at least one firmware payload result was attempted and every payload result succeeded.
        """
        payload_results: list[DownloadResult] = []
        try:
            # Get extraction patterns from configuration
            extract_patterns = self._get_extraction_patterns()
            exclude_patterns = self._get_exclude_patterns()

            # Download manifest JSON files separately so they are categorized correctly
            # and so release-level firmware-<version>.json is always retained.
            raw_manifest_results = self.firmware_downloader.download_manifests(release)
            manifest_results = (
                raw_manifest_results if isinstance(raw_manifest_results, list) else []
            )
            for result in manifest_results:
                self._handle_download_result(result, FILE_TYPE_FIRMWARE_MANIFEST)

            # Filter binary assets based on selection/exclude rules.
            assets_to_download = [
                asset
                for asset in release.assets
                if (
                    asset.name
                    and not self._is_firmware_manifest_asset(asset.name)
                    and self.firmware_downloader.should_download_release(
                        release.tag_name, asset.name
                    )
                )
            ]

            # Unmatched selections are evaluated on every release, matched
            # or not: a partial match must never silently satisfy the
            # selection, and the caller uses the same verdict to deny the
            # release latest eligibility.
            unmatched_selection = (
                self.firmware_downloader.describe_unmatched_firmware_selection(release)
            )

            if not assets_to_download:
                if manifest_results:
                    logger.info(
                        "Release %s has manifests but no firmware assets matched current selection/exclude filters",
                        release.tag_name,
                    )
                else:
                    logger.info(
                        "Release %s found, but no assets matched current selection/exclude filters",
                        release.tag_name,
                    )
                # Zero-match selections are reported as explicit failures so
                # a legacy board token that matches no release asset is never
                # silently skipped.
                if unmatched_selection:
                    logger.warning(
                        "Firmware selection failure for release %s: %s",
                        release.tag_name,
                        unmatched_selection,
                    )
                return False

            if unmatched_selection:
                logger.warning(
                    "Firmware selection failure for release %s: %s",
                    release.tag_name,
                    unmatched_selection,
                )

            # Download each asset in the release
            for asset in assets_to_download:
                # Download the firmware ZIP
                download_result = self.firmware_downloader.download_firmware(
                    release, asset
                )
                payload_results.append(download_result)
                self._handle_download_result(download_result, FILE_TYPE_FIRMWARE)

                # If download succeeded, extract files if AUTO_EXTRACT is enabled.
                # Skip extraction when a release is intentionally skipped (e.g., revoked).
                if (
                    download_result.success
                    and self.config.get("AUTO_EXTRACT", False)
                    and asset.name.lower().endswith(".zip")
                    and not (
                        getattr(download_result, "was_skipped", False)
                        and getattr(download_result, "error_type", None)
                        == ERROR_TYPE_REVOKED_RELEASE
                    )
                ):
                    extract_result = self.firmware_downloader.extract_firmware(
                        release, asset, extract_patterns, exclude_patterns
                    )
                    payload_results.append(extract_result)
                    self._handle_download_result(extract_result, "firmware_extraction")

            return bool(payload_results) and all(
                self._counts_as_completed_result(result) for result in payload_results
            )
        except (requests.RequestException, OSError, ValueError, TypeError) as e:
            logger.error(f"Error downloading firmware release {release.tag_name}: {e}")
            return False

    def _is_firmware_manifest_asset(self, asset_name: str) -> bool:
        """
        Determine whether a firmware release asset name is a manifest JSON file.

        This includes both per-device manifests (`*.mt.json`) and release-level
        manifests (`firmware-<version>.json`).
        """
        asset_name_lower = asset_name.lower()
        return asset_name_lower.endswith(FIRMWARE_MANIFEST_EXTENSION) or (
            asset_name_lower.startswith(FIRMWARE_DIR_PREFIX)
            and asset_name_lower.endswith(".json")
            and not asset_name_lower.endswith(FIRMWARE_MANIFEST_EXTENSION)
        )

    def _has_selected_non_manifest_firmware_asset(self, release: Release) -> bool:
        """Check whether a firmware release has at least one selected non-manifest asset.

        Releases with no assets or only manifest assets are excluded from latest
        eligibility. A release qualifies only when at least one non-manifest
        payload asset matches the configured firmware selection.
        """
        assets = getattr(release, "assets", None) or []
        if not assets:
            return False
        non_manifest = [
            a
            for a in assets
            if getattr(a, "name", None) and not self._is_firmware_manifest_asset(a.name)
        ]
        if not non_manifest:
            return False
        return any(
            self.firmware_downloader.should_download_release(release.tag_name, a.name)
            for a in non_manifest
        )

    def _get_extraction_patterns(self) -> List[str]:
        """
        Retrieve extraction filename patterns from the orchestrator configuration.

        Returns:
            List[str]: Filename patterns to extract. If the configured value is a single string, it is returned as a one-element list.
        """
        patterns = self.config.get("EXTRACT_PATTERNS", [])
        return patterns if isinstance(patterns, list) else [patterns]

    def _get_exclude_patterns(self) -> List[str]:
        """
        Normalize and return filename patterns to exclude from processing.

        If the configuration key "EXCLUDE_PATTERNS" is missing, returns an empty list. If the configured value is a string, it is wrapped in a single-element list; if it is already a list, it is returned unchanged.

        Returns:
            List[str]: Filename patterns to exclude.
        """
        patterns = self.config.get("EXCLUDE_PATTERNS", [])
        return patterns if isinstance(patterns, list) else [patterns]

    def _handle_download_result(
        self, result: DownloadResult, operation_type: str
    ) -> None:
        """
        Record a download result by adding it to the orchestrator's success or failure lists and logging the outcome.

        Parameters:
            result (DownloadResult): The result of a download attempt. If `result.success` is True the result is appended to `download_results`; if `result.success` is False it is appended to `failed_downloads`. A `was_skipped` attribute on `result` (when present and True) is treated as a skipped success.
            operation_type (str): Human-readable operation/category used in logs (for example 'client app', 'firmware', or include 'prerelease' to indicate prerelease handling).
        """
        if result.success:
            self.download_results.append(result)
            if getattr(result, "was_skipped", False) is True:
                if "prerelease" not in operation_type:
                    logger.debug("Skipped %s: %s", operation_type, result.release_tag)
            else:
                completed_name = (
                    os.path.basename(str(result.file_path))
                    if result.file_path
                    else result.release_tag
                )
                logger.debug("Completed %s: %s", operation_type, completed_name)
        else:
            self.failed_downloads.append(result)
            error_msg = result.error_message or "Unknown error"
            logger.error(
                f"Failed {operation_type} for {result.release_tag}: {error_msg}"
            )
            if result.download_url:
                logger.error(f"URL: {result.download_url}")

    def _find_pending_nightly_entry(
        self, url: str, name: str
    ) -> Optional[Dict[str, Any]]:
        """Return the pending nightly entry matching a download URL and asset
        name, so recovery can refresh its metadata in place."""
        for entry in self._pending_nightly_entries:
            entry_url = str(
                entry.get("download_url") or entry.get("browser_download_url") or ""
            )
            if entry_url == str(url) and entry.get("name") == name:
                return entry
        return None

    def _retry_failed_downloads(self) -> None:
        """
        Retry failed downloads using per-result metadata and exponential backoff.

        Reads MAX_RETRIES, RETRY_DELAY_SECONDS, and RETRY_BACKOFF_FACTOR from configuration, separates failures into retryable and non-retryable groups, and attempts retries for eligible failures. Each retry increments the result's retry count, stamps a retry timestamp, updates the error message with retry context, waits using exponential backoff, and records the retry outcome (successful retries are moved to completed results; persistent failures are marked non-retryable and retained). After processing, replaces the stored failed downloads with the remaining non-retryable failures and generates a summary report of retry activity.
        """
        if not self.failed_downloads:
            return

        # Get retry configuration
        max_retries = self.config.get("MAX_RETRIES", 3)
        retry_delay = self.config.get("RETRY_DELAY_SECONDS", 0)
        retry_backoff_factor = self.config.get("RETRY_BACKOFF_FACTOR", 2.0)

        logger.info(
            f"Retrying {len(self.failed_downloads)} failed downloads with enhanced retry logic..."
        )

        retryable_failures: List[DownloadResult] = []
        non_retryable_failures: List[DownloadResult] = []

        # Separate retryable and non-retryable failures
        original_failures = list(self.failed_downloads)
        for failed_result in original_failures:
            if failed_result.is_retryable and failed_result.retry_count < max_retries:
                retryable_failures.append(failed_result)
            else:
                non_retryable_failures.append(failed_result)

        logger.info(
            f"Found {len(retryable_failures)} retryable failures and {len(non_retryable_failures)} non-retryable failures"
        )

        remaining_failures: List[DownloadResult] = list(non_retryable_failures)

        # Process retryable failures with exponential backoff
        for i, failed_result in enumerate(retryable_failures):
            try:
                # Calculate delay with exponential backoff
                current_delay = retry_delay * (
                    retry_backoff_factor**failed_result.retry_count
                )
                current_delay = min(current_delay, MAX_RETRY_DELAY)
                logger.info(
                    f"Waiting {current_delay:.1f} seconds before retry attempt {failed_result.retry_count + 1}/{max_retries}..."
                )

                if current_delay > 0:
                    time.sleep(current_delay)

                # Update retry metadata
                failed_result.retry_count += 1
                failed_result.retry_timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
                original_error = failed_result.error_message or "Unknown error"
                failed_result.error_message = f"Retry attempt {failed_result.retry_count}/{max_retries} - Original: {original_error}"

                # Log detailed retry information
                logger.info(f"Retrying download {i + 1}/{len(retryable_failures)}:")
                logger.info(f"  - Release: {failed_result.release_tag}")
                logger.info(f"  - URL: {failed_result.download_url}")
                logger.info(f"  - File: {failed_result.file_path}")
                logger.info(f"  - Error: {failed_result.error_type}")
                logger.info(f"  - Attempt: {failed_result.retry_count}/{max_retries}")

                retry_result = self._retry_single_failure(failed_result)
                operation = f"{retry_result.file_type or 'unknown'}_retry"
                if retry_result.success:
                    failed_result.success = True
                    failed_result.file_path = retry_result.file_path
                    failed_result.file_size = retry_result.file_size
                    failed_result.extracted_files = retry_result.extracted_files
                    failed_result.error_message = None
                    failed_result.error_type = None
                    failed_result.error_details = None
                    failed_result.http_status_code = None
                    failed_result.is_retryable = False
                    failed_result.was_skipped = retry_result.was_skipped

                    self.download_results.append(failed_result)
                    logger.debug(
                        "Completed %s: %s", operation, failed_result.release_tag
                    )
                else:
                    failed_result.success = False
                    failed_result.file_path = (
                        retry_result.file_path or failed_result.file_path
                    )
                    failed_result.extracted_files = retry_result.extracted_files
                    failed_result.error_message = (
                        retry_result.error_message or failed_result.error_message
                    )
                    failed_result.error_type = retry_result.error_type
                    failed_result.error_details = retry_result.error_details
                    failed_result.http_status_code = retry_result.http_status_code
                    failed_result.is_retryable = retry_result.is_retryable
                    failed_result.was_skipped = False

                    remaining_failures.append(failed_result)
                    error_msg = failed_result.error_message or "Unknown error"
                    logger.error(
                        "Failed %s for %s: %s",
                        operation,
                        failed_result.release_tag,
                        error_msg,
                    )
                    if failed_result.download_url:
                        logger.error("URL: %s", failed_result.download_url)

            except (requests.RequestException, OSError, ValueError, TypeError) as e:
                logger.error(f"Retry failed for {failed_result.release_tag}: {e}")
                # Mark as non-retryable after max attempts
                failed_result.is_retryable = False
                failed_result.error_message = f"Max retries exceeded: {e!s}"
                remaining_failures.append(failed_result)

        # Update the failed downloads list with remaining failures (including failed retries)
        self.failed_downloads = remaining_failures

        # Generate detailed retry report
        self._generate_retry_report(retryable_failures, non_retryable_failures)

    def _create_failure_result(
        self,
        failed_result: DownloadResult,
        file_path: Path,
        download_url: str,
        file_type: str,
        error_message: str,
        exception_message: Optional[str] = None,
        is_retryable_override: Optional[bool] = None,
    ) -> DownloadResult:
        """
        Create a standardized failure DownloadResult populated for retry handling.

        Parameters:
            failed_result (DownloadResult): Original failed result whose metadata (release_tag, file_size, retry_count, retry_timestamp) will be carried forward.
            file_path (Path): Target filesystem path for the attempted download.
            download_url (str): URL that was being downloaded.
            file_type (str): Logical file type to record (e.g., "client_app", "firmware").
            error_message (str): Human-readable description of the failure.
            exception_message (Optional[str]): Optional low-level exception text to prefer over error_message when present.
            is_retryable_override (Optional[bool]): If provided, explicitly sets the result's retryability; otherwise retryability is derived from retry_count and MAX_RETRIES config.

        Returns:
            DownloadResult: A failure result with success=False, populated error fields, preserved retry metadata, and an `is_retryable` flag.
        """
        if is_retryable_override is not None:
            is_retryable = is_retryable_override
        else:
            is_retryable = failed_result.retry_count < self.config.get("MAX_RETRIES", 3)

        final_message = exception_message or error_message

        return DownloadResult(
            success=False,
            release_tag=failed_result.release_tag,
            file_path=file_path,
            download_url=download_url,
            file_size=failed_result.file_size,
            file_type=file_type,
            retry_count=failed_result.retry_count,
            retry_timestamp=failed_result.retry_timestamp,
            error_message=final_message,
            error_type=ERROR_TYPE_RETRY_FAILURE,
            error_details=failed_result.error_details,
            is_retryable=is_retryable,
        )

    def _retry_single_failure(self, failed_result: DownloadResult) -> DownloadResult:
        """
        Attempt a single retry of a previously failed download using metadata from the provided DownloadResult.

        Parameters:
            failed_result (DownloadResult): The original failed download result containing the URL, target path, retry counters, and file type used to perform the retry.

        Returns:
            DownloadResult: A result representing the outcome of the retry. On success the returned result has `success=True` and contains the validated file path; on failure the returned result has `success=False` and includes an error message and updated `is_retryable`/retry metadata.
        """
        url = failed_result.download_url
        target_path = str(failed_result.file_path) if failed_result.file_path else None
        file_type = failed_result.file_type or FILE_TYPE_UNKNOWN

        if not url or not target_path:
            return DownloadResult(
                success=False,
                release_tag=failed_result.release_tag,
                file_path=failed_result.file_path,
                download_url=url,
                file_size=failed_result.file_size,
                file_type=file_type,
                retry_count=failed_result.retry_count,
                retry_timestamp=failed_result.retry_timestamp,
                error_message="Retry skipped: missing URL or target path",
                error_type=ERROR_TYPE_RETRY_FAILURE,
                is_retryable=False,
            )

        try:
            if file_type == FILE_TYPE_BOOTLOADER:
                # Bootloader retries re-verify against the manifest digest
                # recorded on the failed result; a generic download would
                # skip that verification.
                return self.bootloader_downloader.retry_bootloader_asset(failed_result)
            downloader: Optional[BaseDownloader] = None
            if file_type in (
                FILE_TYPE_CLIENT_APP,
                FILE_TYPE_CLIENT_APP_PRERELEASE,
                FILE_TYPE_APP_SNAPSHOT,
                "android",
                "android_prerelease",
                FILE_TYPE_DESKTOP,
                FILE_TYPE_DESKTOP_PRERELEASE,
            ):
                downloader = self.client_app_downloader
            elif file_type in (
                FILE_TYPE_FIRMWARE,
                FILE_TYPE_FIRMWARE_PRERELEASE,
                FILE_TYPE_FIRMWARE_MANIFEST,
                FILE_TYPE_FIRMWARE_PRERELEASE_REPO,
                FILE_TYPE_FIRMWARE_NIGHTLY,
            ):
                downloader = self.firmware_downloader
            if downloader:
                # Nightly retries are handled as a self-contained branch:
                # re-derive and validate the canonical managed path, reject
                # symlinked paths before download, then download + validate +
                # chmod. Non-nightly retries follow the generic path unchanged.
                if file_type == FILE_TYPE_FIRMWARE_NIGHTLY:
                    return self._retry_nightly_failure(
                        failed_result, url, target_path, file_type
                    )
                ok = downloader.download(url, target_path)
                if ok and downloader.verify(target_path):
                    if file_type in (
                        FILE_TYPE_CLIENT_APP,
                        FILE_TYPE_CLIENT_APP_PRERELEASE,
                        FILE_TYPE_APP_SNAPSHOT,
                        "android",
                        "android_prerelease",
                        "desktop",
                        "desktop_prerelease",
                        FILE_TYPE_DESKTOP,
                        FILE_TYPE_DESKTOP_PRERELEASE,
                    ):
                        if (
                            failed_result.file_size is not None
                            and os.path.getsize(target_path) != failed_result.file_size
                        ):
                            downloader.cleanup_file(target_path)
                            return self._create_failure_result(
                                failed_result,
                                Path(target_path),
                                url,
                                file_type,
                                "Retry attempt failed",
                                "Downloaded client app asset size did not match expected size",
                                is_retryable_override=False,
                            )
                        zip_checker = getattr(downloader, "_is_zip_intact", None)
                        if (
                            str(target_path).lower().endswith(".zip")
                            and callable(zip_checker)
                            and not zip_checker(target_path)
                        ):
                            downloader.cleanup_file(target_path)
                            return self._create_failure_result(
                                failed_result,
                                Path(target_path),
                                url,
                                file_type,
                                "Retry attempt failed",
                                "Downloaded client app ZIP failed post-download validation",
                                is_retryable_override=False,
                            )
                    if file_type == FILE_TYPE_FIRMWARE_MANIFEST:
                        try:
                            with open(
                                target_path, "r", encoding="utf-8"
                            ) as manifest_file:
                                json.load(manifest_file)
                        except (json.JSONDecodeError, OSError, ValueError):
                            downloader.cleanup_file(target_path)
                            return self._create_failure_result(
                                failed_result,
                                Path(target_path),
                                url,
                                file_type,
                                "Retry attempt failed",
                                "Downloaded manifest is not valid JSON",
                                is_retryable_override=False,
                            )
                    return DownloadResult(
                        success=True,
                        release_tag=failed_result.release_tag,
                        file_path=Path(target_path),
                        download_url=url,
                        file_size=failed_result.file_size,
                        file_type=file_type,
                        retry_count=failed_result.retry_count,
                        retry_timestamp=failed_result.retry_timestamp,
                        error_message=None,
                        is_retryable=False,
                    )
            else:
                logger.debug("Retry not supported for file type: %s", file_type)

            # If we reach here, retry failed verification or download
            return self._create_failure_result(
                failed_result, Path(target_path), url, file_type, "Retry attempt failed"
            )

        except (requests.RequestException, OSError, ValueError, TypeError) as exc:
            logger.error(f"Retry exception for {failed_result.release_tag}: {exc}")
            return self._create_failure_result(
                failed_result,
                Path(target_path),
                url,
                file_type,
                "",
                str(exc),
                is_retryable_override=False,
            )

    def _retry_nightly_failure(
        self,
        failed_result: DownloadResult,
        url: str,
        target_path: str,
        file_type: str,
    ) -> DownloadResult:
        """
        Retry a firmware-nightly asset failure with canonical path re-derivation.

        Mutation order (outside paths are never touched until canonical proof):
          1. Validate build-id and sanitize the basename.
          2. Derive the canonical managed target (non-writing) and compare
             the normalized failed path to it. If they differ, reject
             immediately — nothing is removed, created, or downloaded.
          3. Only after exact canonical proof: if the canonical target is a
             symlink, unlink it link-only (never following it). External
             targets are never touched.
          4. Run the full resolver for ancestor/containment validation.
          5. Reject any symlink in the managed ancestor chain.
          6. Download + validate + chmod (same as the initial download path).

        Non-nightly retries are unaffected.
        """
        fd = self.firmware_downloader
        build_id = failed_result.release_tag
        if not isinstance(build_id, str) or not fd.validate_nightly_build_id(build_id):
            return self._create_failure_result(
                failed_result,
                Path(target_path),
                url,
                file_type,
                "Retry attempt failed",
                f"Invalid firmware-nightly build-id: {build_id!r}",
                is_retryable_override=False,
            )

        basename = os.path.basename(target_path)
        # Sanitize name so we can compute the canonical path for comparison
        # without calling the full resolver (which raises on a symlinked
        # target in non-write mode).
        try:
            safe_name = fd._sanitize_required(basename, "nightly asset name")
        except ValueError as exc:
            return self._create_failure_result(
                failed_result,
                Path(target_path),
                url,
                file_type,
                "Retry attempt failed",
                f"Unsafe firmware-nightly asset name: {exc}",
                is_retryable_override=False,
            )
        if safe_name != basename or safe_name in ("", ".", ".."):
            return self._create_failure_result(
                failed_result,
                Path(target_path),
                url,
                file_type,
                "Retry attempt failed",
                "Firmware-nightly retry target has unsafe multi-component name",
                is_retryable_override=False,
            )

        # Derive the canonical managed target (non-writing) for comparison.
        canonical_expected = os.path.join(
            fd._nightly_root_for_safety(), build_id, safe_name
        )

        # Compare normalized paths FIRST. Outside regular and symlink paths
        # are untouched — nothing is removed or created until canonical proof.
        if os.path.normpath(canonical_expected) != os.path.normpath(target_path):
            return self._create_failure_result(
                failed_result,
                Path(target_path),
                url,
                file_type,
                "Retry attempt failed",
                "Firmware-nightly retry target is not the canonical managed path",
                is_retryable_override=False,
            )

        # Only after exact canonical proof may the canonical symlink be
        # unlinked (link-only, never following it). External targets are
        # never touched.
        target_was_symlink = os.path.islink(target_path)
        if target_was_symlink:
            fd._remove_nightly_target_and_hash(target_path)

        # Full validation via the shared resolver (ancestor checks,
        # containment, target symlink). The target symlink was already
        # removed above, so this validates the remaining ancestor chain.
        try:
            canonical = fd.get_nightly_target_path(build_id, basename, create=False)
        except ValueError as exc:
            return self._create_failure_result(
                failed_result,
                Path(target_path),
                url,
                file_type,
                "Retry attempt failed",
                f"Unsafe firmware-nightly path: {exc}",
                is_retryable_override=False,
            )

        # Reject any symlink in the managed path chain (build dir, nightly
        # root). The target symlink was already removed above; if it was
        # present, reject the retry so the next run downloads fresh.
        build_dir = os.path.dirname(canonical)
        nightly_root = os.path.dirname(build_dir)
        if (
            target_was_symlink
            or os.path.islink(build_dir)
            or os.path.islink(nightly_root)
        ):
            return self._create_failure_result(
                failed_result,
                Path(target_path),
                url,
                file_type,
                "Retry attempt failed",
                "Firmware-nightly retry refused through symlink path",
                is_retryable_override=False,
            )

        try:
            ok = fd.download(url, canonical)
        except (requests.RequestException, OSError, ValueError) as exc:
            return self._create_failure_result(
                failed_result,
                Path(canonical),
                url,
                file_type,
                "",
                str(exc),
            )
        if not ok or not fd.verify(canonical):
            return self._create_failure_result(
                failed_result, Path(canonical), url, file_type, "Retry attempt failed"
            )

        details = failed_result.error_details
        expected_md5 = (
            details.get("expected_md5") if isinstance(details, dict) else None
        )
        ok_v, reason = fd._validate_nightly_asset(
            canonical,
            basename,
            failed_result.file_size,
            expected_md5=expected_md5,
        )
        if not ok_v:
            target_id = (
                details.get("nightly_target_id") if isinstance(details, dict) else None
            )
            if isinstance(target_id, str) and target_id:
                entry = self._find_pending_nightly_entry(url, basename) or {
                    "name": basename,
                    "download_url": url,
                    "size": failed_result.file_size,
                    "expected_md5": expected_md5,
                    "nightly_target_id": target_id,
                }
                recovered = fd._recover_nightly_asset_with_cache_busted_retry(
                    entry, build_id, canonical, basename, url, reason
                )
                if recovered is not None:
                    if recovered.success:
                        return DownloadResult(
                            success=True,
                            release_tag=failed_result.release_tag,
                            file_path=recovered.file_path,
                            download_url=url,
                            file_size=recovered.file_size,
                            file_type=file_type,
                            retry_count=failed_result.retry_count,
                            retry_timestamp=failed_result.retry_timestamp,
                            error_message=None,
                            is_retryable=False,
                        )
                    return self._create_failure_result(
                        failed_result,
                        Path(canonical),
                        url,
                        file_type,
                        "Retry attempt failed",
                        recovered.error_message
                        or "Downloaded nightly asset failed validation",
                        is_retryable_override=False,
                    )
            fd._remove_nightly_target_and_hash(canonical)
            return self._create_failure_result(
                failed_result,
                Path(canonical),
                url,
                file_type,
                "Retry attempt failed",
                f"Downloaded nightly asset failed validation: {reason}",
                is_retryable_override=False,
            )

        # Executable bit only after the file has been validated.
        if basename.lower().endswith(".sh") and os.name != "nt":
            try:
                os.chmod(canonical, EXECUTABLE_PERMISSIONS)
            except OSError:
                pass

        return DownloadResult(
            success=True,
            release_tag=failed_result.release_tag,
            file_path=Path(canonical),
            download_url=url,
            file_size=failed_result.file_size,
            file_type=file_type,
            retry_count=failed_result.retry_count,
            retry_timestamp=failed_result.retry_timestamp,
            error_message=None,
            is_retryable=False,
        )

    def _generate_retry_report(
        self,
        retryable_failures: List[DownloadResult],
        non_retryable_failures: List[DownloadResult],
    ) -> None:
        """
        Log a structured report summarizing retry outcomes for failed downloads.

        Produces aggregate statistics and breakdowns including total failures, count of retryable
        and non-retryable failures, retry success rate, per-file-type counts, distribution by
        retry attempt, and counts by error reason. Also logs the effective retry configuration
        (max retries, base delay, backoff factor).

        Parameters:
            retryable_failures (List[DownloadResult]): Failures that were subject to retry attempts.
            non_retryable_failures (List[DownloadResult]): Failures that were not eligible for retries.
        """
        total_failures = len(retryable_failures) + len(non_retryable_failures)
        retry_success_rate = 0.0

        if retryable_failures:
            # Count how many retries succeeded (by checking if they're no longer in failed_downloads)
            successful_retries = len(retryable_failures) - len(
                [f for f in retryable_failures if f in self.failed_downloads]
            )
            retry_success_rate = (successful_retries / len(retryable_failures)) * 100

        logger.info("\n" + "=" * 60)
        logger.info("📊 DETAILED RETRY REPORT")
        logger.info("=" * 60)

        logger.info("📈 Overall Statistics:")
        logger.info(f"  - Total failures processed: {total_failures}")
        logger.info(f"  - Retryable failures: {len(retryable_failures)}")
        logger.info(f"  - Non-retryable failures: {len(non_retryable_failures)}")
        logger.info(f"  - Retry success rate: {retry_success_rate:.1f}%")

        if retryable_failures:
            logger.info("\n🔄 Retryable Failures Summary:")
            by_type: Dict[str, int] = {}
            for failure in retryable_failures:
                failure_type = failure.file_type or FILE_TYPE_UNKNOWN
                by_type[failure_type] = by_type.get(failure_type, 0) + 1

            for file_type, count in by_type.items():
                logger.info(f"  - {file_type}: {count} failures")

            # Show retry distribution
            by_attempt: Dict[int, int] = {}
            for failure in retryable_failures:
                attempt = failure.retry_count
                by_attempt[attempt] = by_attempt.get(attempt, 0) + 1

            logger.info("\n📊 Retry Attempt Distribution:")
            for attempt, count in sorted(by_attempt.items()):
                logger.info(f"  - Attempt {attempt}: {count} failures")

        if non_retryable_failures:
            logger.info("\n❌ Non-Retryable Failures Summary:")
            by_reason: Dict[str, int] = {}
            for failure in non_retryable_failures:
                reason = failure.error_type or ERROR_TYPE_UNKNOWN
                by_reason[reason] = by_reason.get(reason, 0) + 1

            for reason, count in by_reason.items():
                logger.info(f"  - {reason}: {count} failures")

        logger.info("\n💡 Retry Configuration:")
        logger.info(f"  - Max retries: {self.config.get('MAX_RETRIES', 3)}")
        logger.info(
            f"  - Base delay: {self.config.get('RETRY_DELAY_SECONDS', 0)} seconds"
        )
        logger.info(
            f"  - Backoff factor: {self.config.get('RETRY_BACKOFF_FACTOR', 2.0)}"
        )

        logger.info("=" * 60 + "\n")

    def _enhance_download_results_with_metadata(self) -> None:
        """
        Populate missing metadata fields on aggregated download results after a pipeline run.

        For each DownloadResult in `download_results` and `failed_downloads` this infers a missing `file_type` from the result's `file_path` (mapping to "client_app", "firmware", "repository", or "unknown") and, for failed results lacking retry data, sets `is_retryable` using `_is_download_retryable(result)` and initializes `retry_count` to 0.
        """
        for result in self.download_results + self.failed_downloads:
            # Set file type based on file path if not already set
            if not result.file_type and result.file_path:
                # Convert to Path for reliable path component checking
                file_path = (
                    Path(result.file_path)
                    if not isinstance(result.file_path, Path)
                    else result.file_path
                )
                file_path_str = str(result.file_path)
                path_parts = file_path.parts

                # Check repository first since repo paths contain both firmware and repo directories
                if REPO_DOWNLOADS_DIR in path_parts:
                    result.file_type = FILE_TYPE_REPOSITORY
                elif APKS_DIR_NAME in path_parts or is_client_app_asset_name(
                    file_path.name
                ):
                    result.file_type = FILE_TYPE_CLIENT_APP
                elif self._is_firmware_manifest_asset(file_path.name):
                    result.file_type = FILE_TYPE_FIRMWARE_MANIFEST
                elif FIRMWARE_DIR_NAME in path_parts or file_path_str.endswith(
                    (".zip", ".bin", ".elf")
                ):
                    result.file_type = FILE_TYPE_FIRMWARE
                else:
                    result.file_type = FILE_TYPE_UNKNOWN

            # Set retry metadata for failed downloads
            if not result.success and result.retry_count is None:
                result.is_retryable = self._is_download_retryable(result)
                result.retry_count = 0

    def _is_download_retryable(self, result: DownloadResult) -> bool:
        """
        Decide if a failed download should be retried based on the result's error_type.

        Parameters:
            result (DownloadResult): The failed download result to evaluate.

        Returns:
            true if the failure is considered retryable, false otherwise.

        Notes:
            - Treats `network_error`, `connection_error`, `timeout`, `http_error`, `rate_limit`, and `temporary_failure` as retryable.
            - Treats `permission_error`, `validation_error`, `corrupted_file`, `disk_full`, `invalid_url`, and `authentication_error` as non-retryable.
            - Unknown or missing `error_type` defaults to retryable.
        """
        if not result.error_type:
            return True  # Unknown errors are retryable by default

        # These error types are generally retryable
        retryable_errors = {
            "network_error",
            "connection_error",
            "timeout",
            "http_error",
            "rate_limit",
            "temporary_failure",
        }

        # These error types are generally not retryable
        non_retryable_errors = {
            "permission_error",
            "validation_error",
            "corrupted_file",
            "disk_full",
            "invalid_url",
            "authentication_error",
        }

        if result.error_type in retryable_errors:
            return True
        elif result.error_type in non_retryable_errors:
            return False
        else:
            # Default to retryable for unknown error types
            return True

    def _log_download_summary(self, start_time: float) -> None:
        """
        Log a concise summary of the download pipeline results.

        Logs the elapsed time since `start_time`, counts of successfully downloaded assets (excluding skipped),
        counts of skipped successful downloads, and the number of failed downloads. Emits a warning if any downloads failed.

        Parameters:
            start_time (float): Epoch timestamp (seconds) marking when the pipeline started (as returned by time.time()).
        """
        elapsed_time = time.time() - start_time
        downloaded = [
            result
            for result in self.download_results
            if result.success and getattr(result, "was_skipped", False) is not True
        ]
        skipped = [
            result
            for result in self.download_results
            if result.success and getattr(result, "was_skipped", False) is True
        ]
        total_failures = len(self.failed_downloads)

        logger.debug("Download pipeline completed")
        logger.debug(f"Time taken: {elapsed_time:.2f} seconds")
        if (
            not downloaded
            and total_failures == 0
            and not self.release_check_failed
            and self.bootloader_run_state
            not in (BootloaderRunState.CHECK_FAILED, BootloaderRunState.INCOMPLETE)
        ):
            logger.debug("All assets are up to date.")
        else:
            # Group results by product category
            client_app_downloads = [
                r
                for r in downloaded
                if r.file_type
                in (
                    FILE_TYPE_CLIENT_APP,
                    FILE_TYPE_CLIENT_APP_PRERELEASE,
                    FILE_TYPE_APP_SNAPSHOT,
                )
            ]
            firmware_downloads = [
                r
                for r in downloaded
                if r.file_type
                in (
                    FILE_TYPE_FIRMWARE,
                    FILE_TYPE_FIRMWARE_NIGHTLY,
                    FILE_TYPE_FIRMWARE_PRERELEASE,
                    FILE_TYPE_FIRMWARE_PRERELEASE_REPO,
                    FILE_TYPE_FIRMWARE_MANIFEST,
                )
            ]

            # Group failures by product category
            client_app_failures = [
                f
                for f in self.failed_downloads
                if f.file_type
                in (
                    FILE_TYPE_CLIENT_APP,
                    FILE_TYPE_CLIENT_APP_PRERELEASE,
                    FILE_TYPE_APP_SNAPSHOT,
                )
            ]
            firmware_failures = [
                f
                for f in self.failed_downloads
                if f.file_type
                in (
                    FILE_TYPE_FIRMWARE,
                    FILE_TYPE_FIRMWARE_NIGHTLY,
                    FILE_TYPE_FIRMWARE_PRERELEASE,
                    FILE_TYPE_FIRMWARE_PRERELEASE_REPO,
                    FILE_TYPE_FIRMWARE_MANIFEST,
                )
            ]

            if client_app_downloads or client_app_failures:
                failure_part = (
                    f", {len(client_app_failures)} failed"
                    if client_app_failures
                    else ""
                )
                logger.info(
                    f"Client apps: {len(client_app_downloads)} downloaded{failure_part}"
                )
            if firmware_downloads or firmware_failures:
                failure_part = (
                    f", {len(firmware_failures)} failed" if firmware_failures else ""
                )
                logger.info(
                    f"Firmware: {len(firmware_downloads)} downloaded{failure_part}"
                )
        if skipped:
            logger.debug("Skipped %d existing assets", len(skipped))

        if total_failures > 0:
            logger.warning(
                f"{total_failures} downloads failed - check logs for details"
            )

    def log_firmware_release_history_summary(self) -> None:
        """
        Emit firmware release summaries when firmware release history and releases are available.

        Logs three reports via the firmware release history manager: a release channel summary, a release status summary, and a duplicate base-version summary. If the `FILTER_REVOKED_RELEASES` config is enabled, revoked firmware releases are excluded from the channel and status summaries. If the `KEEP_LAST_BETA` config is enabled, the channel summary's retention window may be expanded to include the most recent beta release according to the configured firmware keep limit.

        Uses `self.firmware_releases_selected` (the actual set of releases processed
        during the download phase) as the source of truth for the summary when available.
        This ensures the summary accurately reflects the retained firmware set, including
        any beta appended via KEEP_LAST_BETA behavior.
        """
        if not self.firmware_release_history or not self.firmware_releases:
            return

        manager = self.firmware_downloader.release_history_manager
        keep_limit_for_summary = self._get_firmware_keep_limit()
        keep_last_beta = self.config.get("KEEP_LAST_BETA", DEFAULT_KEEP_LAST_BETA)
        filter_revoked = self.config.get(
            "FILTER_REVOKED_RELEASES", DEFAULT_FILTER_REVOKED_RELEASES
        )

        # Use the actual selected releases as source of truth when available
        # These are the releases that were actually processed/retained during the run
        if self.firmware_releases_selected:
            releases_for_summary = self.firmware_releases_selected
            # Apply revoked filtering if enabled (beta appended via KEEP_LAST_BETA
            # may need to be checked for revoked status)
            if filter_revoked:
                releases_for_summary = [
                    release
                    for release in releases_for_summary
                    if not self.firmware_downloader.is_release_revoked(release)
                ]
            # Update keep_limit_for_summary to match actual count when using selected set
            keep_limit_for_summary = len(releases_for_summary)
        else:
            # Fallback: reconstruct from all releases (legacy behavior)
            releases_for_summary = self.firmware_releases
            if filter_revoked:
                releases_for_summary = [
                    release
                    for release in self.firmware_releases
                    if not self.firmware_downloader.is_release_revoked(release)
                ]

            if keep_last_beta:
                keep_limit_for_summary = manager.expand_keep_limit_to_include_beta(
                    releases_for_summary, keep_limit_for_summary
                )

        manager.log_release_channel_summary(
            releases_for_summary, label="Firmware", keep_limit=keep_limit_for_summary
        )

        kept_releases = manager.get_releases_for_summary(
            releases_for_summary, keep_limit=keep_limit_for_summary
        )
        kept_tags = {release.tag_name for release in kept_releases}
        entries = self.firmware_release_history.get("entries")
        entries_dict = entries if isinstance(entries, dict) else {}
        filtered_history: Dict[str, Any] = {
            "entries": {
                tag: entry for tag, entry in entries_dict.items() if tag in kept_tags
            }
        }

        manager.log_release_status_summary(filtered_history, label="Firmware")
        manager.log_duplicate_base_versions(kept_releases, label="Firmware")
        self._log_prerelease_summary()

    def _log_prerelease_summary(self) -> None:
        """
        Log prerelease history details that were captured during firmware downloads.

        The summary is emitted near other release history reports so prerelease commit
        information appears with the final summaries instead of during the download loop.
        """
        summary = self.firmware_prerelease_summary
        if not summary:
            return

        self.firmware_prerelease_summary = None

        if "available_history_entries" in summary:
            history_entries = summary.get("available_history_entries") or []
        else:
            history_entries = summary.get("history_entries") or []
        clean_latest_release = summary.get("clean_latest_release")
        expected_version = summary.get("expected_version")

        if not history_entries:
            if "available_history_entries" in summary:
                logger.debug(
                    "Skipping prerelease summary: no verified available prereleases"
                )
            else:
                logger.debug("Skipping prerelease summary: missing history_entries")
            return
        if not isinstance(clean_latest_release, str):
            logger.debug(
                "Skipping prerelease summary: clean_latest_release is not a string (got %s)",
                type(clean_latest_release).__name__,
            )
            return
        if not isinstance(expected_version, str):
            logger.debug(
                "Skipping prerelease summary: expected_version is not a string (got %s)",
                type(expected_version).__name__,
            )
            return

        self.firmware_downloader.log_prerelease_summary(
            history_entries, clean_latest_release, expected_version
        )

    def _get_firmware_keep_limit(self) -> int:
        """
        Get the configured firmware versions-to-keep limit as a non-negative integer.

        If the configuration value is missing or cannot be converted to an integer, the default
        DEFAULT_FIRMWARE_VERSIONS_TO_KEEP is returned.

        Returns:
            int: The configured limit coerced to an int and clamped to zero or greater.
        """
        raw_keep_limit = self.config.get(
            "FIRMWARE_VERSIONS_TO_KEEP", DEFAULT_FIRMWARE_VERSIONS_TO_KEEP
        )
        try:
            return max(0, int(raw_keep_limit))
        except (TypeError, ValueError):
            return int(DEFAULT_FIRMWARE_VERSIONS_TO_KEEP)

    def get_download_statistics(self) -> Dict[str, Any]:
        """
        Summarizes download attempts and outcomes for the current run.

        Returns:
            dict: Mapping with the following keys:
                - "total_downloads": number of attempted downloads (excludes skipped results).
                - "successful_downloads": number of completed, non-skipped downloads.
                - "skipped_downloads": number of downloads marked as skipped.
                - "failed_downloads": number of failed downloads.
                - "success_rate": overall success percentage as a float (0-100).
                - "client_app_downloads": count of successful client app artifact downloads.
                - "firmware_downloads": count of successful firmware artifact downloads.
                - "repository_downloads": count of repository downloads (always 0 for automatic pipeline).
        """
        downloaded = [
            result
            for result in self.download_results
            if result.success and getattr(result, "was_skipped", False) is not True
        ]
        failed = self._get_unique_failures()
        skipped = [
            result
            for result in self.download_results
            if result.success and getattr(result, "was_skipped", False) is True
        ]
        attempted = len(downloaded) + len(failed)
        return {
            # "Downloads" excludes skipped results for legacy-parity reporting.
            "total_downloads": attempted,
            "successful_downloads": len(downloaded),
            "skipped_downloads": len(skipped),
            "failed_downloads": len(failed),
            "success_rate": self._calculate_success_rate(),
            "client_app_downloads": self._count_artifact_downloads(
                FILE_TYPE_CLIENT_APP
            ),
            "repository_downloads": 0,
        }

    def _get_unique_failures(self) -> List[DownloadResult]:
        """Return failed, non-skipped results without double-counting retry state."""
        failed = [
            result
            for result in self.download_results
            if not result.success and getattr(result, "was_skipped", False) is not True
        ]
        result_ids = {id(result) for result in self.download_results}
        failed.extend(
            result
            for result in self.failed_downloads
            if id(result) not in result_ids
            and getattr(result, "was_skipped", False) is not True
        )
        return failed

    def _calculate_success_rate(self) -> float:
        """
        Compute the percentage of attempted downloads that completed successfully.

        Returns:
            float: Percentage (0.0-100.0) of successful downloads. Returns 100.0 when there were no attempted downloads.
        """
        downloaded_count = sum(
            1
            for result in self.download_results
            if result.success and getattr(result, "was_skipped", False) is not True
        )
        failed_count = len(self._get_unique_failures())
        attempted = downloaded_count + failed_count
        return (downloaded_count / attempted) * 100 if attempted > 0 else 100.0

    def _count_artifact_downloads(self, file_type_filter: str) -> int:
        """Count completed assets in the shared artifact family."""
        groups = {
            FILE_TYPE_CLIENT_APP: {
                FILE_TYPE_CLIENT_APP,
                FILE_TYPE_CLIENT_APP_PRERELEASE,
                FILE_TYPE_APP_SNAPSHOT,
                "android",
                "android_prerelease",
                FILE_TYPE_DESKTOP,
                FILE_TYPE_DESKTOP_PRERELEASE,
            },
            FILE_TYPE_FIRMWARE: {
                FILE_TYPE_FIRMWARE,
                FILE_TYPE_FIRMWARE_PRERELEASE,
                FILE_TYPE_FIRMWARE_MANIFEST,
                FILE_TYPE_FIRMWARE_PRERELEASE_REPO,
            },
        }
        group = groups.get(file_type_filter, {file_type_filter})
        return sum(
            1
            for result in self.download_results
            if result.success
            and getattr(result, "was_skipped", False) is not True
            and (
                result.file_type in group
                or (
                    not result.file_type
                    and result.file_path
                    and file_type_filter in str(result.file_path)
                )
            )
        )

    def cleanup_old_versions(self) -> None:
        """
        Prune locally stored client app and firmware artifacts according to configured retention settings and remove prerelease directories marked as deleted.

        This routine reads retention settings (e.g., `APP_VERSIONS_TO_KEEP`, `FIRMWARE_VERSIONS_TO_KEEP`) and instructs the client app and firmware downloaders to remove older releases. When firmware retention is applied, the `KEEP_LAST_BETA` setting is honored if present. After pruning releases, it removes any prerelease directories that have been recorded as deleted. On filesystem or configuration-related errors (`OSError`, `ValueError`, `TypeError`) it logs an error.
        """
        try:
            logger.info("Cleaning up old versions...")

            app_keep = self.config.get(
                "APP_VERSIONS_TO_KEEP", DEFAULT_APP_VERSIONS_TO_KEEP
            )
            self.client_app_downloader.cleanup_old_versions(
                app_keep, cached_releases=self.client_app_releases
            )

            # Clean up firmware versions
            firmware_keep = self._get_firmware_keep_limit()
            keep_last_beta = self.config.get("KEEP_LAST_BETA", DEFAULT_KEEP_LAST_BETA)
            self.firmware_downloader.cleanup_old_versions(
                firmware_keep,
                cached_releases=self.firmware_releases,
                keep_last_beta=keep_last_beta,
            )
            self._cleanup_deleted_prereleases()

            logger.info("Old version cleanup completed")

        except (OSError, ValueError, TypeError) as e:
            logger.error(f"Error cleaning up old versions: {e}")

    def _derive_firmware_prerelease_admission_floor(
        self, latest_firmware_release: Optional[str]
    ) -> Tuple[Optional[str], Optional[str]]:
        """
        Derive the clean stable release tag and the expected prerelease base
        version used as the admission floor for firmware prerelease cleanup
        and status display.

        Takes ``latest_firmware_release`` (the raw tag from
        ``get_latest_release_tag()``) so callers that already fetched it do not
        pay a second call. Returns ``(clean_latest_release, expected_version)``
        where either may be ``None`` when the tag is missing or too malformed
        to derive a next-patch base. Callers use ``expected_version`` as a
        parseability gate: a ``None`` value means the tag is too malformed to
        admit any prerelease base, so the caller should early-return.
        """
        if not latest_firmware_release:
            return None, None
        clean_latest_release = (
            self.version_manager.extract_clean_version(latest_firmware_release)
            or latest_firmware_release
        )
        expected_version = self.version_manager.calculate_expected_prerelease_version(
            clean_latest_release
        )
        return clean_latest_release, expected_version

    def _cleanup_deleted_prereleases(self) -> None:
        """
        Remove local firmware prerelease directories that are recorded as deleted in prerelease history.

        Queries the prerelease commit history for the expected firmware prerelease version derived from the latest firmware release. For each history entry with status "deleted", verifies the directory name is safe and removes the corresponding directory under the firmware prereleases folder if it exists. Uses the configured cache and the optional GitHub token when fetching history. Network and filesystem errors are caught and logged; the function does not raise on those errors.
        """
        try:
            # This logic is specific to firmware prereleases from meshtastic.github.io
            latest_firmware_release = self.firmware_downloader.get_latest_release_tag()
            if not latest_firmware_release:
                return
            clean_latest_release, expected_version = (
                self._derive_firmware_prerelease_admission_floor(
                    latest_firmware_release
                )
            )
            if not clean_latest_release or not expected_version:
                return

            history = self.prerelease_manager.get_prerelease_commit_history(
                clean_latest_release,
                cache_manager=self.cache_manager,
                github_token=self.config.get("GITHUB_TOKEN"),
                allow_env_token=self.config.get("ALLOW_ENV_TOKEN", True),
                force_refresh=False,
            )

            deleted_entries = [e for e in history if e.get("status") == "deleted"]
            if not deleted_entries:
                return

            prerelease_base_dir = (
                Path(self.firmware_downloader.download_dir)
                / FIRMWARE_DIR_NAME
                / FIRMWARE_PRERELEASES_DIR_NAME
            )
            if not prerelease_base_dir.exists():
                return

            for entry in deleted_entries:
                directory_name = entry.get("directory")
                if not directory_name:
                    continue

                safe_name = os.path.basename(directory_name)
                if not safe_name or safe_name != directory_name:
                    logger.warning(
                        "Skipping unsafe prerelease directory name: %s", directory_name
                    )
                    continue
                dir_to_delete = prerelease_base_dir / safe_name
                if dir_to_delete.exists() and dir_to_delete.is_dir():
                    logger.info(
                        f"Removing deleted prerelease directory: {directory_name}"
                    )
                    if not _safe_rmtree(
                        str(dir_to_delete), str(prerelease_base_dir), directory_name
                    ):
                        logger.warning(
                            f"Failed to safely remove directory: {directory_name}"
                        )

        except (requests.RequestException, OSError, ValueError, TypeError) as e:
            logger.error(f"Error during deleted prerelease cleanup: {e}", exc_info=True)

    def get_latest_versions(self) -> Dict[str, Optional[str]]:
        """
        Retrieve the latest known version tags for client app and firmware artifacts, including active prerelease identifiers when available.

        Returns:
            Dict[str, Optional[str]]: Mapping with keys:
                - "client_app": latest client app release tag or None
                - "firmware": latest firmware release tag or None
                - "firmware_prerelease": active firmware prerelease identifier (without "firmware-" prefix when applicable) or None
                - "firmware_nightly": tracked firmware-nightly build-id or None
                - "client_app_prerelease": latest client app prerelease tag or None
        """
        firmware_prerelease = None
        latest_firmware_release = self.firmware_downloader.get_latest_release_tag()

        active_dir = self.latest_available_firmware_prerelease_dir
        if active_dir and active_dir.startswith(FIRMWARE_DIR_PREFIX):
            firmware_prerelease = active_dir[len(FIRMWARE_DIR_PREFIX) :]
        elif active_dir:
            firmware_prerelease = active_dir

        if (
            latest_firmware_release
            and firmware_prerelease is None
            and not self.firmware_prerelease_availability_checked
        ):
            clean_latest_release, expected_version = (
                self._derive_firmware_prerelease_admission_floor(
                    latest_firmware_release
                )
            )
            if expected_version and clean_latest_release:
                # Do not force refresh here to avoid API calls just for status display
                active_dir, _ = (
                    self.prerelease_manager.get_latest_active_prerelease_from_history(
                        clean_latest_release,
                        cache_manager=self.cache_manager,
                        github_token=self.config.get("GITHUB_TOKEN"),
                        allow_env_token=self.config.get("ALLOW_ENV_TOKEN", True),
                        force_refresh=False,
                    )
                )
                if active_dir and active_dir.startswith(FIRMWARE_DIR_PREFIX):
                    firmware_prerelease = active_dir[len(FIRMWARE_DIR_PREFIX) :]
                else:
                    firmware_prerelease = active_dir

        firmware_nightly = self._get_latest_firmware_nightly_build_id()

        app_releases = self._ensure_client_app_releases()
        # Display the semantic-max stable release, not the raw API-order head:
        # GitHub list order is publish order and may not be the highest version.
        latest_stable_app = self._select_latest_successful_release(
            [r for r in app_releases if self._is_client_app_stable_release(r)]
        )
        latest_app_release = (
            latest_stable_app.tag_name if latest_stable_app is not None else None
        )
        latest_app_prerelease = (
            self.client_app_downloader.get_latest_prerelease_tag(app_releases)
            if app_releases
            else None
        )

        return {
            "client_app": latest_app_release,
            "client_app_prerelease": latest_app_prerelease,
            "firmware": latest_firmware_release,
            "firmware_prerelease": firmware_prerelease,
            "firmware_nightly": firmware_nightly,
        }

    def _get_latest_firmware_nightly_build_id(self) -> Optional[str]:
        """Return the tracked firmware-nightly build-id, preferring the run-scoped value."""
        if self.latest_firmware_nightly_build_id:
            return self.latest_firmware_nightly_build_id
        try:
            tracking_path = self.cache_manager.get_cache_file_path(
                LATEST_FIRMWARE_NIGHTLY_JSON_FILE
            )
            data = self.cache_manager.read_json(tracking_path)
        except (OSError, ValueError, TypeError):
            return None
        if not isinstance(data, dict):
            return None
        build_id = data.get("build_id")
        return build_id if isinstance(build_id, str) and build_id else None

    def update_version_tracking(self) -> None:
        """
        Refresh recorded latest release tags for client app and firmware and update prerelease tracking.

        If per-run release caches are present, uses them; otherwise fetches the most recent release for each artifact and updates the corresponding downloader's latest release tag. Invokes prerelease tracking refresh and logs an error if the update fails.

        For client apps, a run-scoped outcome from this run's processing wins: the latest successful/completed stable release is recorded, and a processing run with no successful stable release leaves existing tracking unchanged. Without such an outcome, the semantic-max stable release is recorded instead of the API-order list head.
        """
        try:
            # Use cached releases if available
            app_releases = self._ensure_client_app_releases()
            firmware_releases = self._ensure_firmware_releases()

            # Update tracking
            if self.client_app_run_processed:
                # Only a run-scoped successful/completed stable outcome may
                # move tracking. A processing run without one (e.g. the newest
                # release was skipped for unmatched selection) must leave the
                # existing tracking unchanged.
                latest_app_tag = self.latest_client_app_tag
            else:
                # Direct call without a processing run: record the semantic
                # max stable release instead of the API-order list head.
                latest_stable_app = self._select_latest_successful_release(
                    [r for r in app_releases if self._is_client_app_stable_release(r)]
                )
                latest_app_tag = (
                    latest_stable_app.tag_name
                    if latest_stable_app is not None
                    else None
                )
            if latest_app_tag:
                self.client_app_downloader.update_latest_release_tag(latest_app_tag)
            if firmware_releases:
                # Track the same release the download pass targets: highest
                # version, preferring non-revoked releases. The raw list head
                # is API publish order and may be a revoked release, which
                # would poison the latest-tag tracking (summary display,
                # Wi-Fi-skip comparison, and the deleted-prerelease floor).
                latest_tracked_firmware = self._select_latest_release_by_version(
                    firmware_releases
                )
                if latest_tracked_firmware is not None:
                    self.firmware_downloader.update_latest_release_tag(
                        latest_tracked_firmware.tag_name
                    )

            # Manage prerelease tracking files
            self._manage_prerelease_tracking()

        except (requests.RequestException, OSError, ValueError, TypeError) as e:
            logger.error(f"Error updating version tracking: {e}")

    def _refresh_commit_history_cache(self) -> None:
        """
        Refresh the commit history cache for prerelease filtering.

        Uses the prerelease manager to fetch recent repository commits with the configured GitHub token.
        This is used to determine which prereleases should be kept or filtered out.
        """
        try:
            logger.debug("Refreshing commit history cache...")
            self.prerelease_manager.fetch_recent_repo_commits(
                DEFAULT_PRERELEASE_COMMITS_TO_FETCH,
                cache_manager=self.cache_manager,
                github_token=self.config.get("GITHUB_TOKEN"),
                allow_env_token=self.config.get("ALLOW_ENV_TOKEN", True),
            )
            logger.debug("Commit history cache refreshed")
        except (requests.RequestException, OSError, ValueError, TypeError) as e:
            logger.error(f"Error refreshing commit history cache: {e}")

    def _manage_prerelease_tracking(self) -> None:
        """
        Manage prerelease tracking files for client app and firmware artifacts.

        Cleans up superseded prerelease directories and ensures prerelease tracking files remain consistent for each artifact type.
        """
        try:
            logger.info("Managing prerelease tracking files...")

            # Share recent commits with downloaders for prerelease filtering
            self._refresh_commit_history_cache()

            # Manage client app prerelease tracking once for the unified app tree.
            self.client_app_downloader.manage_prerelease_tracking_files(
                cached_releases=self.client_app_releases
            )

            # Manage firmware prerelease tracking - pass cached releases to avoid redundant API calls
            self.firmware_downloader.manage_prerelease_tracking_files(
                cached_releases=self.firmware_releases
            )

            logger.info("Prerelease tracking management completed")

        except (OSError, ValueError, TypeError) as e:
            logger.error(f"Error managing prerelease tracking: {e}")
