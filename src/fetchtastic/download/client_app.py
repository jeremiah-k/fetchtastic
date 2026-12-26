"""
Meshtastic client app asset downloader.

Client app assets include Android APKs and Desktop installers published from the
Meshtastic-Android release feed. Storage is intentionally platform-neutral:

- app/<version>/
- app/prerelease/<version>/
- app/snapshots/<versionCode>/ (rolling snapshot debug builds)
"""

import filecmp
import fnmatch
import json
import os
import re
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests  # type: ignore[import-untyped]

from fetchtastic.client_app_config import normalize_client_app_config
from fetchtastic.client_release_discovery import (
    is_android_asset_name,
    is_client_app_prerelease_tag,
    is_desktop_asset_name,
    is_release_at_or_above_minimum,
    is_release_prerelease,
    is_snapshot_tag,
)
from fetchtastic.constants import (
    APKS_DIR_NAME,
    APP_DIR_NAME,
    APP_PRERELEASES_DIR_NAME,
    APP_SNAPSHOTS_DIR_NAME,
    CLIENT_APP_RELEASE_HISTORY_JSON_FILE,
    DEFAULT_APP_SNAPSHOT_VERSIONS_TO_KEEP,
    DEFAULT_APP_VERSIONS_TO_KEEP,
    DEFAULT_CHECK_APP_SNAPSHOTS,
    DEFAULT_CREATE_LATEST_SYMLINKS,
    ERROR_TYPE_FILESYSTEM,
    ERROR_TYPE_NETWORK,
    ERROR_TYPE_VALIDATION,
    FILE_TYPE_APP_SNAPSHOT,
    FILE_TYPE_CLIENT_APP,
    FILE_TYPE_CLIENT_APP_PRERELEASE,
    GITHUB_MAX_PER_PAGE,
    LATEST_APP_SNAPSHOT_JSON_FILE,
    LATEST_CLIENT_APP_PRERELEASE_JSON_FILE,
    LATEST_CLIENT_APP_RELEASE_JSON_FILE,
    LATEST_POINTER_NAME,
    MESHTASTIC_CLIENT_APP_RELEASES_URL,
    MESHTASTIC_CLIENT_APP_SNAPSHOT_RELEASE_URL,
    RELEASE_SCAN_COUNT,
    SNAPSHOT_VERSION_CODE_PATTERN,
)
from fetchtastic.log_utils import logger
from fetchtastic.utils import (
    _classify_fdroid_apk_pattern,
    coerce_bool,
    expand_apk_selected_patterns,
    expand_fdroid_flavor_patterns,
    extract_base_name,
    make_github_api_request,
    matches_selected_patterns,
)

from .base import BaseDownloader
from .cache import CacheManager, parse_iso_datetime_utc
from .files import _safe_rmtree, _sanitize_path_component
from .github_source import (
    GithubReleaseSource,
    create_asset_from_github_data,
    create_release_from_github_data,
)
from .interfaces import Asset, DownloadResult, Release
from .latest_pointer import remove_latest_pointer, update_latest_pointer
from .prerelease_history import PrereleaseHistoryManager
from .release_history import ReleaseHistoryManager
from .version import VersionManager

MIN_CLIENT_APP_TRACKED_VERSION = (2, 7, 0)

# Snapshot debug-build asset names: androidApp-{flavor}-{abi}-debug-{versionCode}.apk
_SNAPSHOT_VERSION_CODE_RE = re.compile(SNAPSHOT_VERSION_CODE_PATTERN)
_DESKTOP_SNAPSHOT_VERSION_CODE_RE = re.compile(r"-(\d+)(\.[^.]+)$")
# Managed snapshot build dirs are <YYYYMMDD>-<HHMMSS>-<versionCode>; plain
# <versionCode> dirs are legacy downloads and must sort below timestamped ones.
_SNAPSHOT_TIMESTAMPED_DIR_RE = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9]+")
# Release title: "Snapshot {versionCode} ({commit_sha})"
_SNAPSHOT_COMMIT_SHA_RE = re.compile(r"\(([0-9a-f]{7,40})\)")

# Semantic APK identity parsing for snapshot-aware asset matching.
# Stable names: app-{flavor}-{abi}-release.apk, app-{flavor}-release.apk
# Snapshot names: androidApp-{flavor}-{abi}-debug-{versionCode}.apk
_SNAPSHOT_APK_FLAVORS = ("fdroid", "foss", "google")
# Meshtastic-Android renamed the fdroid flavor to foss (rolling snapshots and
# v2.8.6+ assets use foss names; releases through v2.8.5 keep fdroid names).
_FLAVOR_ALIASES = {"fdroid": "foss"}
_SNAPSHOT_APK_ABIS = ("arm64-v8a", "armeabi-v7a", "universal", "x86_64", "x86")
_ABI_WILDCARD = "*"  # Sentinel for "any ABI" (glob metacharacter detected)


@dataclass
class ApkIdentity:
    """Semantic identity for snapshot-aware APK matching."""

    flavor: str
    abi: str | None  # str=exact, _ABI_WILDCARD=any, None=default(universal)


# Legacy generic official APK names that don't carry a flavor token.
_LEGACY_GENERIC_APK_NAMES = frozenset(
    {"meshtastic.apk", "app-release.apk", "app.apk", "meshtastic-app.apk"}
)


def _parse_apk_identity(name: str) -> ApkIdentity | None:
    """Extract flavor and abi from a stable or snapshot Android APK name/pattern.

    ``abi`` has three states:
    - A concrete ABI string (e.g. ``"arm64-v8a"``) for exact matching.
    - ``_ABI_WILDCARD`` (``"*"``) when ``*``/``?`` glob metacharacters are
      present without a literal ABI token — meaning "any ABI for this flavor."
    - ``None`` when no ABI is specified and no wildcard is present — meaning
      "default to universal only."

    Character-class patterns (``[...]``) are resolved via ``fnmatch`` against
    known ABIs so that ``app-fdroid-[u]niversal-release.apk`` narrows to
    universal rather than broadening to every ABI.

    ``fdroid`` normalizes to the ``foss`` flavor: the upstream rename means a
    ``fdroid`` pattern or asset and its ``foss`` counterpart share one identity,
    so selections match assets from either naming generation.
    """
    lower = (name or "").lower()
    if not lower.endswith(".apk"):
        return None
    basename = lower.rsplit("/", 1)[-1]
    if basename in _LEGACY_GENERIC_APK_NAMES:
        return ApkIdentity(flavor="google", abi=None)
    detected = next((f for f in _SNAPSHOT_APK_FLAVORS if f in lower), None)
    if detected is None:
        return None
    flavor = _FLAVOR_ALIASES.get(detected, detected)
    abi = next((a for a in _SNAPSHOT_APK_ABIS if a in lower), None)
    if abi is None and "[" in lower:
        abi = _resolve_character_class_abi(lower)
        if abi is None:
            # Malformed character class — do not fall through to * ? wildcard.
            return ApkIdentity(flavor=flavor, abi=None)
    if abi is not None:
        return ApkIdentity(flavor=flavor, abi=abi)
    if "*" in lower or "?" in lower:
        return ApkIdentity(flavor=flavor, abi=_ABI_WILDCARD)
    return ApkIdentity(flavor=flavor, abi=None)


def _resolve_character_class_abis(lower: str) -> list[str]:
    """Resolve every known ABI matched by a pattern containing ``[``."""
    import fnmatch as _fnmatch

    flavor = next((f for f in _SNAPSHOT_APK_FLAVORS if f in lower), None)
    if flavor is None:
        return []
    matches: list[str] = []
    for known_abi in _SNAPSHOT_APK_ABIS:
        # Check stable alias: app-<flavor>-<abi>-release.apk
        if _fnmatch.fnmatch(f"app-{flavor}-{known_abi}-release.apk", lower):
            matches.append(known_abi)
            continue
        # Check androidApp stable alias: androidapp-<flavor>-<abi>-release.apk
        if _fnmatch.fnmatch(f"androidapp-{flavor}-{known_abi}-release.apk", lower):
            matches.append(known_abi)
            continue
        # Check snapshot alias: androidapp-<flavor>-<abi>-debug-<digits>.apk
        if _fnmatch.fnmatch(f"androidapp-{flavor}-{known_abi}-debug-12345.apk", lower):
            matches.append(known_abi)
    return matches


def _resolve_character_class_abi(lower: str) -> str | None:
    """Try to resolve a known ABI from a pattern containing ``[`` via fnmatch."""
    matches = _resolve_character_class_abis(lower)
    return matches[0] if matches else None


def _matches_generic_apk_patterns(
    asset_name: str, expanded_patterns: list[str]
) -> bool:
    """Match flavorless glob patterns by filename, then legacy substring rules."""
    lowered_name = asset_name.lower()
    for pattern in expanded_patterns:
        if not isinstance(pattern, str):
            continue
        stripped = pattern.strip()
        if not stripped:
            continue
        if any(ch in stripped for ch in "*?[") and fnmatch.fnmatchcase(
            lowered_name, stripped.lower()
        ):
            return True
    return matches_selected_patterns(asset_name, expanded_patterns)


def _pattern_matches_apk_semantically(
    asset_name: str, asset_id: ApkIdentity, pattern: str
) -> bool:
    """Return whether one raw selected pattern matches an Android APK asset."""
    pat_id = _parse_apk_identity(pattern)
    if pat_id is None:
        return _matches_generic_apk_patterns(
            asset_name, expand_apk_selected_patterns([pattern])
        )
    if pat_id.flavor != asset_id.flavor:
        return False
    is_legacy_generic = (
        pat_id.abi is None
        and "[" not in pattern
        and _classify_fdroid_apk_pattern(pattern) == "legacy"
    )
    pattern_abi = _ABI_WILDCARD if is_legacy_generic else pat_id.abi
    asset_abi = asset_id.abi if asset_id.abi is not None else "universal"
    if "[" in pattern:
        matched_abis = _resolve_character_class_abis(pattern.lower())
        if matched_abis:
            return asset_abi in matched_abis
    if pattern_abi == _ABI_WILDCARD:
        return True
    if pattern_abi is None:
        return asset_abi == "universal"
    return asset_abi == pattern_abi


def _matches_apk_selection_semantically(
    asset_name: str,
    selected_patterns: list[str],
    expanded_patterns: list[str],
) -> bool:
    """Return whether an Android APK asset matches any configured pattern.

    Pattern ABI states mirror ``_parse_apk_identity``:
    - Exact ABI (e.g. ``arm64-v8a``) matches only that ABI.
    - Wildcard (e.g. ``*fdroid*.apk``) matches every ABI for the flavor.
    - No ABI (e.g. ``app-google-release.apk``) matches universal only.
    - Malformed character classes fail closed to universal only.

    Each raw pattern is evaluated independently and the results are combined
    with OR semantics, so a generic wildcard and an explicit ABI pattern can
    both contribute selections. Assets without an explicit ABI token (for
    example legacy ``meshtastic.apk``) are treated as universal so they match
    google release assets.
    """
    raw_patterns = [
        pattern.strip()
        for pattern in selected_patterns
        if isinstance(pattern, str) and pattern.strip()
    ]
    asset_id = _parse_apk_identity(asset_name)
    if asset_id is None:
        return _matches_generic_apk_patterns(asset_name, expanded_patterns)
    return any(
        _pattern_matches_apk_semantically(asset_name, asset_id, pattern)
        for pattern in raw_patterns
    )


def is_client_app_asset_name(asset_name: str) -> bool:
    """Return True when the asset is a supported client app artifact."""
    return is_android_asset_name(asset_name) or is_desktop_asset_name(asset_name)


def _parse_snapshot_vc_from_dirname(name: str) -> int | None:
    """Extract versionCode from a snapshot directory name.

    Handles both plain ``<versionCode>`` and timestamp-prefixed
    ``<YYYYMMDD-HHMMSS>-<versionCode>`` formats.
    """
    if re.fullmatch(r"[0-9]+", name):
        return int(name)
    match = re.fullmatch(r"([0-9]{8}-[0-9]{6})-([0-9]+)", name)
    if match:
        try:
            datetime.strptime(match.group(1), "%Y%m%d-%H%M%S")
        except ValueError:
            return None
        return int(match.group(2))
    return None


def _snapshot_dir_order_key(name: str) -> tuple[int, str]:
    """Rank managed snapshot dirs of one versionCode for discovery and retention.

    Timestamp-prefixed dirs hold the current build location; plain
    ``<versionCode>`` dirs are legacy downloads and always sort oldest.
    """
    if _SNAPSHOT_TIMESTAMPED_DIR_RE.fullmatch(name):
        return (1, name)
    return (0, name)


def _is_client_app_prerelease_by_name(
    tag_name: str, version_manager: VersionManager | None = None
) -> bool:
    """Return whether a client app tag should be treated as a tracked prerelease."""
    if not is_client_app_prerelease_tag(tag_name):
        return False
    manager = version_manager or VersionManager()
    return is_release_at_or_above_minimum(
        tag_name,
        minimum_version=MIN_CLIENT_APP_TRACKED_VERSION,
        version_manager=manager,
    )


class MeshtasticClientAppDownloader(BaseDownloader):
    """
    Downloader for Meshtastic client app assets.

    This is the primary lifecycle owner for app/<version>/,
    app/prerelease/<version>/, and app/snapshots/<versionCode>/.
    """

    def __init__(self, config: dict[str, Any], cache_manager: CacheManager):
        normalized_config = normalize_client_app_config(config)
        super().__init__(normalized_config, cache_manager)
        self.client_app_releases_url = MESHTASTIC_CLIENT_APP_RELEASES_URL
        self.github_source = GithubReleaseSource(
            releases_url=MESHTASTIC_CLIENT_APP_RELEASES_URL,
            cache_manager=cache_manager,
            config=self.config,
        )
        self.latest_release_file = LATEST_CLIENT_APP_RELEASE_JSON_FILE
        self.latest_prerelease_file = LATEST_CLIENT_APP_PRERELEASE_JSON_FILE
        self.latest_snapshot_file = LATEST_APP_SNAPSHOT_JSON_FILE
        # True when the most recent get_releases() call failed (transport /
        # HTTP / payload error) rather than legitimately finding no releases.
        # Fail-open callers read this to tell the two apart.
        self.last_releases_fetch_failed: bool = False
        self.last_snapshot_fetch_failed: bool = False
        self.latest_release_path = self.cache_manager.get_cache_file_path(
            self.latest_release_file
        )
        self.release_history_path = self.cache_manager.get_cache_file_path(
            CLIENT_APP_RELEASE_HISTORY_JSON_FILE
        )
        self.release_history_manager = ReleaseHistoryManager(
            self.cache_manager, self.release_history_path
        )

    def _get_app_base_dir(self) -> str:
        return os.path.join(self.download_dir, APP_DIR_NAME)

    def update_latest_pointer_for_release(self, release: Release) -> bool:
        """Best-effort update of app latest pointer for a completed release."""
        if not coerce_bool(
            self.config.get("CREATE_LATEST_SYMLINKS", DEFAULT_CREATE_LATEST_SYMLINKS),
            DEFAULT_CREATE_LATEST_SYMLINKS,
        ):
            return False
        try:
            safe_release = self._get_storage_tag_for_release(release)
            parent_dir = (
                self._ensure_prerelease_base_dir()
                if self._is_client_app_prerelease(release)
                else self._get_app_base_dir()
            )
            return update_latest_pointer(
                parent_dir,
                safe_release,
                LATEST_POINTER_NAME,
            )
        except (OSError, ValueError, TypeError) as exc:
            logger.debug(
                "Skipping client app latest pointer for %s: %s",
                release.tag_name,
                exc,
            )
            return False

    def _ensure_prerelease_base_dir(self) -> str:
        """Return the client app prerelease directory, creating it when needed."""
        app_dir = os.path.join(self.download_dir, APP_DIR_NAME)
        prerelease_dir = os.path.join(app_dir, APP_PRERELEASES_DIR_NAME)
        if os.path.islink(app_dir):
            raise ValueError(f"Refusing symlinked client app dir: {app_dir}")
        if os.path.islink(prerelease_dir):
            raise ValueError(
                f"Refusing symlinked client app prerelease dir: {prerelease_dir}"
            )
        download_root = os.path.realpath(self.download_dir)
        prerelease_real = os.path.realpath(prerelease_dir)
        try:
            if os.path.commonpath([download_root, prerelease_real]) != download_root:
                raise ValueError(
                    f"Refusing client app prerelease dir outside download tree: {prerelease_dir}"
                )
        except ValueError as exc:
            raise ValueError(
                f"Refusing unsafe client app prerelease dir: {prerelease_dir}"
            ) from exc
        os.makedirs(prerelease_dir, exist_ok=True)
        return prerelease_dir

    def _get_prerelease_base_dir(self) -> str:
        """Compatibility alias for older callers."""
        return self._ensure_prerelease_base_dir()

    def has_known_2714_prerelease_version_mismatch(self) -> bool:
        """Compatibility no-op for removed Desktop-specific mismatch tracking."""
        return False

    def get_known_2714_prerelease_mismatch_tags(self) -> list[str]:
        """Compatibility no-op for removed Desktop-specific mismatch tracking."""
        return []

    def _get_legacy_android_base_dir(self) -> str:
        return os.path.join(self.download_dir, APKS_DIR_NAME)

    def _get_legacy_prerelease_base_dir(self) -> str:
        return os.path.join(
            self._get_legacy_android_base_dir(), APP_PRERELEASES_DIR_NAME
        )

    def _get_split_android_base_dir(self) -> str:
        return os.path.join(self.download_dir, APP_DIR_NAME, "android")

    def _get_split_android_prerelease_base_dir(self) -> str:
        return os.path.join(
            self._get_split_android_base_dir(), APP_PRERELEASES_DIR_NAME
        )

    def _get_split_desktop_base_dir(self) -> str:
        return os.path.join(self.download_dir, APP_DIR_NAME, "desktop")

    def _get_split_desktop_prerelease_base_dir(self) -> str:
        return os.path.join(
            self._get_split_desktop_base_dir(), APP_PRERELEASES_DIR_NAME
        )

    def _is_within_download_tree(self, path: str) -> bool:
        try:
            download_root = os.path.realpath(self.download_dir)
            candidate = os.path.realpath(path)
            return os.path.commonpath([download_root, candidate]) == download_root
        except ValueError:
            return False

    def _is_safe_managed_dir(self, path: str) -> bool:
        return (
            os.path.isdir(path)
            and not os.path.islink(path)
            and self._is_within_download_tree(path)
        )

    def _is_duplicate_migration_file(
        self, source_path: str, destination_path: str
    ) -> bool:
        try:
            return (
                os.path.isfile(source_path)
                and os.path.isfile(destination_path)
                and not os.path.islink(destination_path)
                and filecmp.cmp(source_path, destination_path, shallow=False)
            )
        except OSError:
            return False

    def _move_legacy_path(self, source_path: str, destination_path: str) -> bool:
        if not os.path.exists(source_path):
            return False
        if os.path.islink(source_path):
            logger.debug(
                "Skipping client app migration because source is symlinked: %s",
                source_path,
            )
            return False

        abs_destination = os.path.abspath(destination_path)
        if os.path.islink(abs_destination):
            logger.debug(
                "Skipping client app migration because destination is symlinked: %s",
                abs_destination,
            )
            return False
        if not self._is_within_download_tree(abs_destination):
            logger.warning(
                "Skipping client app migration because destination is outside download tree: %s",
                abs_destination,
            )
            return False
        try:
            dest_parent = os.path.dirname(abs_destination)
            rel = os.path.relpath(dest_parent, self.download_dir)
            if rel.startswith(".."):
                raise ValueError("destination parent escapes download tree")
            check_dir = self.download_dir
            for part in rel.split(os.sep):
                if part == ".":
                    continue
                check_dir = os.path.join(check_dir, part)
                if os.path.islink(check_dir):
                    logger.warning(
                        "Skipping client app migration because ancestor is symlinked: %s",
                        check_dir,
                    )
                    return False
        except (OSError, ValueError):
            logger.warning(
                "Skipping client app migration because destination ancestor check failed: %s",
                abs_destination,
            )
            return False

        if os.path.isfile(source_path):
            if os.path.exists(abs_destination):
                if self._is_duplicate_migration_file(source_path, abs_destination):
                    try:
                        os.remove(source_path)
                        logger.debug(
                            "Removed duplicate client app migration file already present at destination: %s",
                            source_path,
                        )
                        return True
                    except OSError as exc:
                        logger.warning(
                            "Failed to remove duplicate client app migration file %s: %s",
                            source_path,
                            exc,
                        )
                        return False
                logger.debug(
                    "Skipping client app migration because destination file exists: %s",
                    abs_destination,
                )
                return False
            try:
                os.makedirs(os.path.dirname(abs_destination), exist_ok=True)
                shutil.move(source_path, abs_destination)
                logger.info(
                    "Migrated client app path %s -> %s",
                    source_path,
                    abs_destination,
                )
                return True
            except OSError as exc:
                logger.warning(
                    "Failed to migrate client app path %s -> %s: %s",
                    source_path,
                    abs_destination,
                    exc,
                )
                return False

        if not os.path.isdir(source_path):
            return False

        if os.path.exists(abs_destination) and not os.path.isdir(abs_destination):
            logger.warning(
                "Skipping client app migration because destination is not a directory: %s",
                abs_destination,
            )
            return False

        try:
            os.makedirs(abs_destination, exist_ok=True)
        except OSError as exc:
            logger.warning(
                "Failed to create client app migration destination %s: %s",
                abs_destination,
                exc,
            )
            return False

        moved_any = False
        try:
            for entry in os.listdir(source_path):
                src_entry = os.path.join(source_path, entry)
                dst_entry = os.path.join(abs_destination, entry)
                if os.path.islink(src_entry):
                    logger.warning(
                        "Skipping symlink during client app migration merge: %s",
                        src_entry,
                    )
                    continue
                if os.path.exists(dst_entry):
                    if self._is_duplicate_migration_file(src_entry, dst_entry):
                        try:
                            os.remove(src_entry)
                            logger.debug(
                                "Removed duplicate client app migration file already present at destination: %s",
                                src_entry,
                            )
                            moved_any = True
                        except OSError as exc:
                            logger.warning(
                                "Failed to remove duplicate client app migration file %s: %s",
                                src_entry,
                                exc,
                            )
                        continue
                    logger.debug(
                        "Skipping client app migration file because destination exists: %s",
                        dst_entry,
                    )
                    continue
                shutil.move(src_entry, dst_entry)
                logger.info(
                    "Migrated client app file %s -> %s",
                    src_entry,
                    dst_entry,
                )
                moved_any = True
        except OSError as exc:
            logger.warning(
                "Failed to merge client app directory %s -> %s: %s",
                source_path,
                abs_destination,
                exc,
            )

        if moved_any:
            try:
                remaining = os.listdir(source_path)
                if not remaining:
                    os.rmdir(source_path)
                else:
                    logger.debug(
                        "Keeping source directory after partial merge: %s (%d entries remain)",
                        source_path,
                        len(remaining),
                    )
            except OSError:
                pass

        return moved_any

    def migrate_legacy_layout(self) -> None:
        """
        Migrate legacy app layouts into the unified app tree.

        Sources:
        - apks/<version>
        - apks/prerelease/<version>
        - app/android/<version>
        - app/android/prerelease/<version>
        - app/desktop/<version>
        - app/desktop/prerelease/<version>
        """
        app_dir = self._get_app_base_dir()
        prerelease_dir = os.path.join(app_dir, APP_PRERELEASES_DIR_NAME)
        if os.path.islink(app_dir) or not self._is_within_download_tree(app_dir):
            logger.warning("Skipping client app migration because app root is unsafe")
            return
        try:
            os.makedirs(app_dir, exist_ok=True)
        except OSError as exc:
            logger.warning("Skipping client app migration: %s", exc)
            return

        stable_sources = (
            self._get_legacy_android_base_dir(),
            self._get_split_android_base_dir(),
            self._get_split_desktop_base_dir(),
        )
        prerelease_sources = (
            self._get_legacy_prerelease_base_dir(),
            self._get_split_android_prerelease_base_dir(),
            self._get_split_desktop_prerelease_base_dir(),
        )

        for source_dir in stable_sources:
            self._migrate_entries(source_dir, app_dir)
        try:
            self._ensure_prerelease_base_dir()
        except ValueError as exc:
            logger.warning("Skipping client app prerelease migration: %s", exc)
            return
        for source_dir in prerelease_sources:
            self._migrate_entries(source_dir, prerelease_dir)

        for directory in (
            *prerelease_sources,
            *stable_sources,
        ):
            try:
                os.rmdir(directory)
            except OSError:
                continue

    def migrate_split_layout(self) -> None:
        """Compatibility alias used by older Desktop paths."""
        self.migrate_legacy_layout()

    def _migrate_entries(self, source_dir: str, destination_dir: str) -> None:
        if not self._is_safe_managed_dir(source_dir):
            return
        try:
            with os.scandir(source_dir) as it:
                entries = list(it)
        except OSError as exc:
            logger.warning(
                "Unable to scan client app migration dir %s: %s", source_dir, exc
            )
            return

        for entry in entries:
            if entry.is_symlink():
                logger.warning(
                    "Skipping symlink during client app migration: %s", entry.path
                )
                continue
            if entry.name == APP_PRERELEASES_DIR_NAME:
                continue
            self._move_legacy_path(
                entry.path, os.path.join(destination_dir, entry.name)
            )

    def get_target_path_for_release(
        self,
        release_tag: str,
        file_name: str,
        is_prerelease: bool | None = None,
        release: Release | None = None,
    ) -> str:
        if is_snapshot_tag(release_tag):
            raise ValueError(
                f"Snapshot releases must use dedicated snapshot methods: {release_tag}"
            )
        safe_release = self._sanitize_required(release_tag, "release tag")
        safe_name = self._sanitize_required(file_name, "file name")
        if release is not None:
            safe_release = self._get_storage_tag_for_release(release)
            is_prerelease = self._is_client_app_prerelease(release)
        elif is_prerelease is None:
            is_prerelease = (
                is_client_app_prerelease_tag(release_tag)
                or self.version_manager.is_prerelease_version(release_tag) is True
                or _is_client_app_prerelease_by_name(release_tag, self.version_manager)
            )

        version_dir = self._resolve_release_dir(
            safe_release,
            is_prerelease=bool(is_prerelease),
            create_if_missing=True,
        )
        return os.path.join(version_dir, safe_name)

    def _resolve_release_dir(
        self,
        safe_release: str,
        *,
        is_prerelease: bool,
        create_if_missing: bool,
    ) -> str:
        preferred_base_dir = (
            os.path.join(self.download_dir, APP_DIR_NAME, APP_PRERELEASES_DIR_NAME)
            if is_prerelease
            else os.path.join(self.download_dir, APP_DIR_NAME)
        )
        legacy_base_dirs = (
            (
                self._get_legacy_prerelease_base_dir(),
                self._get_split_android_prerelease_base_dir(),
                self._get_split_desktop_prerelease_base_dir(),
            )
            if is_prerelease
            else (
                self._get_legacy_android_base_dir(),
                self._get_split_android_base_dir(),
                self._get_split_desktop_base_dir(),
            )
        )
        preferred_release_dir = os.path.join(preferred_base_dir, safe_release)
        if os.path.islink(preferred_base_dir) or os.path.islink(preferred_release_dir):
            raise ValueError(
                f"Refusing symlinked client app release dir: {preferred_release_dir}"
            )
        if os.path.exists(preferred_release_dir) and not self._is_safe_managed_dir(
            preferred_release_dir
        ):
            raise ValueError(
                f"Refusing unsafe client app release dir: {preferred_release_dir}"
            )
        if self._is_safe_managed_dir(preferred_release_dir):
            return preferred_release_dir
        for legacy_base_dir in legacy_base_dirs:
            legacy_release_dir = os.path.join(legacy_base_dir, safe_release)
            if os.path.islink(legacy_release_dir):
                logger.warning(
                    "Ignoring symlinked client app legacy dir: %s", legacy_release_dir
                )
                continue
            if self._is_safe_managed_dir(legacy_release_dir):
                if self._move_legacy_path(legacy_release_dir, preferred_release_dir):
                    return preferred_release_dir
                if self._is_safe_managed_dir(preferred_release_dir):
                    return preferred_release_dir
        if create_if_missing:
            if not self._is_within_download_tree(preferred_release_dir):
                raise ValueError(
                    f"Refusing unsafe client app release dir: {preferred_release_dir}"
                )
            os.makedirs(preferred_release_dir, exist_ok=True)
            if not self._is_safe_managed_dir(preferred_release_dir):
                raise ValueError(
                    f"Refusing unsafe client app release dir: {preferred_release_dir}"
                )
        return preferred_release_dir

    def _is_client_app_prerelease(self, release: Release) -> bool:
        if is_snapshot_tag(release.tag_name):
            return False
        return (
            release.prerelease
            or is_client_app_prerelease_tag(release.tag_name)
            or self.version_manager.is_prerelease_version(release.tag_name) is True
            or _is_client_app_prerelease_by_name(release.tag_name, self.version_manager)
        )

    def _is_client_app_stable(self, release: Release) -> bool:
        """Return True only for genuine stable client app releases.

        Snapshot is neither stable nor an ordinary prerelease.
        """
        if is_snapshot_tag(release.tag_name):
            return False
        return not self._is_client_app_prerelease(release)

    def _get_storage_tag_for_release(self, release: Release) -> str:
        if is_snapshot_tag(release.tag_name):
            raise ValueError(
                f"Snapshot releases must use dedicated snapshot methods, not generic storage: {release.tag_name}"
            )
        return self._sanitize_required(release.tag_name, "release tag")

    def update_release_history(
        self, releases: list[Release], *, log_summary: bool = True
    ) -> dict[str, Any] | None:
        if not releases:
            return None
        stable_releases = [r for r in releases if self._is_client_app_stable(r)]
        if not stable_releases:
            return None
        history = self.release_history_manager.update_release_history(stable_releases)
        if log_summary:
            self.release_history_manager.log_release_status_summary(
                history, label="Client app"
            )
        return history

    def format_release_log_suffix(self, release: Release) -> str:
        label = self.release_history_manager.format_release_label(
            release, include_channel=False, include_status=True
        )
        if not label.startswith(release.tag_name):
            return ""
        return label[len(release.tag_name) :]

    def ensure_release_notes(self, release: Release) -> str | None:
        safe_release = _sanitize_path_component(release.tag_name)
        if safe_release is None:
            logger.warning(
                "Skipping release notes for unsafe client app tag: %s",
                release.tag_name,
            )
            return None
        try:
            release_dir = self._resolve_release_dir(
                self._get_storage_tag_for_release(release),
                is_prerelease=self._is_client_app_prerelease(release),
                create_if_missing=True,
            )
        except ValueError:
            return None
        return self._write_release_notes(
            release_dir=release_dir,
            release_tag=release.tag_name,
            body=release.body,
            base_dir=os.path.dirname(release_dir),
        )

    def _is_asset_complete_for_target(self, target_path: str, asset: Asset) -> bool:
        if os.path.islink(target_path):
            return False
        if not os.path.exists(target_path):
            return False
        if (
            asset.size is not None
            and self.file_operations.get_file_size(target_path) != asset.size
        ):
            return False
        if not self.verify(target_path):
            return False
        if target_path.lower().endswith(".zip") and not self._is_zip_intact(
            target_path
        ):
            return False
        return True

    def get_releases(self, limit: int | None = None) -> list[Release]:
        """Fetch client app releases, setting ``last_releases_fetch_failed`` on error.

        The flag is reset to False at the start of every call and set to True
        when the underlying fetch fails (transport / HTTP / payload error), so
        fail-open callers can distinguish a failed check from an empty result.
        """
        self.last_releases_fetch_failed = False
        try:
            max_scan = GITHUB_MAX_PER_PAGE
            raw_keep = self.config.get(
                "APP_VERSIONS_TO_KEEP", DEFAULT_APP_VERSIONS_TO_KEEP
            )
            try:
                min_stable_releases = max(0, int(raw_keep))
            except (TypeError, ValueError):
                logger.warning(
                    "Invalid APP_VERSIONS_TO_KEEP value %r, using default %s",
                    raw_keep,
                    DEFAULT_APP_VERSIONS_TO_KEEP,
                )
                min_stable_releases = int(DEFAULT_APP_VERSIONS_TO_KEEP)
            scan_count = min(max_scan, max(min_stable_releases * 2, RELEASE_SCAN_COUNT))
            if limit is not None:
                if limit <= 0:
                    return []
                scan_count = min(max_scan, limit)

            while True:
                releases_data = self.github_source.fetch_raw_releases_data(
                    {"per_page": scan_count}
                )
                self.last_releases_fetch_failed = self.github_source.last_fetch_failed
                if releases_data is None:
                    return []
                releases: list[Release] = []
                stable_count = 0
                for release_data in releases_data:
                    if not isinstance(release_data, dict):
                        continue
                    assets_data = release_data.get("assets")
                    if not isinstance(assets_data, list) or not assets_data:
                        continue
                    tag_name = release_data.get("tag_name", "")
                    if not isinstance(tag_name, str) or not tag_name.strip():
                        continue
                    if is_snapshot_tag(tag_name):
                        continue
                    if not _is_supported_client_app_release(
                        tag_name, version_manager=self.version_manager
                    ):
                        continue
                    release = Release(
                        tag_name=tag_name,
                        prerelease=_is_client_app_prerelease_payload(release_data),
                        published_at=release_data.get("published_at"),
                        name=release_data.get("name"),
                        body=release_data.get("body"),
                    )
                    for asset_data in assets_data:
                        asset = create_asset_from_github_data(
                            asset_data,
                            tag_name,
                            asset_label="Client app asset",
                        )
                        if asset is not None and is_client_app_asset_name(asset.name):
                            release.assets.append(asset)
                    if not release.assets:
                        continue
                    releases.append(release)
                    if self._is_client_app_stable(release):
                        stable_count += 1
                    if limit is not None and len(releases) >= limit:
                        break
                if limit is not None:
                    return releases
                if (
                    stable_count >= min_stable_releases
                    or len(releases_data) < scan_count
                ):
                    return releases
                if scan_count >= max_scan:
                    return releases
                scan_count = min(max_scan, scan_count * 2)
        except (
            requests.RequestException,
            ValueError,
            KeyError,
            json.JSONDecodeError,
            TypeError,
        ) as exc:
            logger.exception("Error fetching client app releases: %s", exc)
            self.last_releases_fetch_failed = True
            return []

    def get_assets(self, release: Release) -> list[Asset]:
        return [
            asset
            for asset in (release.assets or [])
            if is_client_app_asset_name(asset.name)
        ]

    def get_download_url(self, asset: Asset) -> str:
        return asset.download_url

    def _is_excluded(self, asset_name: str) -> bool:
        exclude = self._get_exclude_patterns()
        if not exclude:
            return False
        lowered_name = asset_name.lower()
        return any(
            fnmatch.fnmatch(lowered_name, pat.lower())
            for pat in expand_fdroid_flavor_patterns(exclude)
        )

    def should_download_asset(self, asset_name: str) -> bool:
        raw_selected = self.config.get("SELECTED_APP_ASSETS")
        if raw_selected is None:
            return False
        if raw_selected == ["*"]:
            if not (
                is_android_asset_name(asset_name) or is_desktop_asset_name(asset_name)
            ):
                return False
            if self._is_excluded(asset_name):
                return False
            return True
        selected = expand_apk_selected_patterns(raw_selected)
        if not selected:
            return False
        if self._is_excluded(asset_name):
            return False
        if is_android_asset_name(asset_name):
            return _matches_apk_selection_semantically(
                asset_name, raw_selected, selected
            )
        return matches_selected_patterns(asset_name, selected)

    def _pattern_matches_recognized_asset(self, pattern: str, asset: Asset) -> bool:
        """Return whether one raw pattern directly matches a recognized asset."""
        asset_name = asset.name or ""
        if not asset_name:
            return False
        expanded = expand_apk_selected_patterns([pattern])
        if not expanded:
            return False
        if is_android_asset_name(asset_name):
            return _matches_apk_selection_semantically(asset_name, [pattern], expanded)
        return matches_selected_patterns(asset_name, expanded)

    def _find_universal_fallback_assets(
        self,
        recognized_assets: list[Asset],
        pattern_id: ApkIdentity,
    ) -> list[Asset]:
        """Return selectable universal assets for the pattern's flavor."""
        fallbacks: list[Asset] = []
        for asset in recognized_assets:
            if not is_android_asset_name(asset.name):
                continue
            asset_id = _parse_apk_identity(asset.name)
            if asset_id is None or asset_id.flavor != pattern_id.flavor:
                continue
            asset_abi = asset_id.abi if asset_id.abi is not None else "universal"
            if asset_abi != "universal":
                continue
            if self._is_excluded(asset.name):
                continue
            fallbacks.append(asset)
        return fallbacks

    def _find_universal_fallback_asset(
        self,
        recognized_assets: list[Asset],
        pattern_id: ApkIdentity,
    ) -> Asset | None:
        """Return the first selectable universal asset for the pattern's flavor."""
        fallbacks = self._find_universal_fallback_assets(recognized_assets, pattern_id)
        return fallbacks[0] if fallbacks else None

    def get_selected_assets(self, release: Release) -> list[Asset]:
        """Return recognized release assets selected by config, with fallback.

        When a configured pattern targets a specific ABI for a flavor but the
        release publishes no asset for that ABI, the release's universal asset
        for the same flavor is selected instead (once), unless excluded.
        """
        recognized_assets = [
            asset for asset in self.get_assets(release) if getattr(asset, "name", None)
        ]
        selected = [
            asset
            for asset in recognized_assets
            if self.should_download_asset(asset.name)
        ]
        selected_names = {asset.name for asset in selected}
        raw_selected = self.config.get("SELECTED_APP_ASSETS")
        if not raw_selected or raw_selected == ["*"]:
            return selected
        raw_patterns = [raw_selected] if isinstance(raw_selected, str) else raw_selected
        for raw_pattern in raw_patterns:
            if not isinstance(raw_pattern, str):
                continue
            pattern = raw_pattern.strip()
            if not pattern:
                continue
            pattern_id = _parse_apk_identity(pattern)
            if (
                pattern_id is None
                or pattern_id.abi is None
                or pattern_id.abi in (_ABI_WILDCARD, "universal")
            ):
                continue
            if any(
                self._pattern_matches_recognized_asset(pattern, asset)
                for asset in recognized_assets
            ):
                continue
            fallback = self._find_universal_fallback_asset(
                recognized_assets, pattern_id
            )
            if fallback is None:
                continue
            logger.warning(
                "Selected client app pattern %s targets ABI %s for flavor %s "
                "but matches no asset in release %s; falling back to universal "
                "asset %s",
                pattern,
                pattern_id.abi,
                pattern_id.flavor,
                release.tag_name,
                fallback.name,
            )
            if fallback.name not in selected_names:
                selected.append(fallback)
                selected_names.add(fallback.name)
        return selected

    def describe_unmatched_client_app_selection(self, release: Release) -> str | None:
        """Describe raw selected patterns that match no recognized release asset.

        Universal fallback selection is reported as a note so a split pattern
        on a universal-only release still warns even though it downloads.
        """
        raw_selected = self.config.get("SELECTED_APP_ASSETS")
        if raw_selected is None:
            return None
        if isinstance(raw_selected, str):
            raw_patterns = [raw_selected]
        else:
            try:
                raw_patterns = list(raw_selected)
            except TypeError:
                return None
        patterns = [
            pattern.strip()
            for pattern in raw_patterns
            if isinstance(pattern, str) and pattern.strip()
        ]
        if not patterns or patterns == ["*"]:
            return None
        recognized_assets = [
            asset for asset in self.get_assets(release) if getattr(asset, "name", None)
        ]
        if not recognized_assets:
            return None
        asset_names = [asset.name for asset in recognized_assets]
        unmatched: list[str] = []
        for pattern in patterns:
            if any(
                self._pattern_matches_recognized_asset(pattern, asset)
                for asset in recognized_assets
            ):
                continue
            detail = (
                f"selected client app pattern '{pattern}' matches no release assets"
            )
            pattern_id = _parse_apk_identity(pattern)
            if (
                pattern_id is not None
                and pattern_id.abi is not None
                and pattern_id.abi not in (_ABI_WILDCARD, "universal")
            ):
                fallback = self._find_universal_fallback_asset(
                    recognized_assets, pattern_id
                )
                if fallback is not None:
                    detail += (
                        f" (ABI {pattern_id.abi} is unavailable for flavor "
                        f"{pattern_id.flavor}; universal fallback "
                        f"'{fallback.name}' will be selected)"
                    )
            unmatched.append(detail)
        if not unmatched:
            return None
        return (
            "; ".join(unmatched)
            + ". Available recognized release assets: "
            + ", ".join(asset_names)
        )

    def download_app(self, release: Release, asset: Asset) -> DownloadResult:
        if is_snapshot_tag(release.tag_name):
            logger.warning(
                "Rejecting snapshot-tagged release %s through generic download_app; "
                "use dedicated snapshot methods instead",
                release.tag_name,
            )
            return self.create_download_result(
                success=False,
                release_tag=release.tag_name,
                file_path=os.path.join(
                    self.download_dir, APP_DIR_NAME, APP_SNAPSHOTS_DIR_NAME
                ),
                error_message="Snapshot releases must use dedicated snapshot download methods",
                download_url=getattr(asset, "download_url", None),
                file_size=getattr(asset, "size", None),
                file_type=FILE_TYPE_APP_SNAPSHOT,
                is_retryable=False,
                error_type=ERROR_TYPE_VALIDATION,
            )
        target_path: str | None = None
        file_type = (
            FILE_TYPE_CLIENT_APP_PRERELEASE
            if self._is_client_app_prerelease(release)
            else FILE_TYPE_CLIENT_APP
        )
        try:
            target_path = self.get_target_path_for_release(
                release.tag_name,
                asset.name,
                is_prerelease=release.prerelease,
                release=release,
            )
            if os.path.islink(target_path):
                raise ValueError(f"Refusing symlinked client app target: {target_path}")
            if self._is_asset_complete_for_target(target_path, asset):
                logger.debug(
                    "Client app asset %s (release %s) already exists and is complete",
                    asset.name,
                    release.tag_name,
                )
                return self.create_download_result(
                    success=True,
                    release_tag=release.tag_name,
                    file_path=target_path,
                    download_url=asset.download_url,
                    file_size=asset.size,
                    file_type=file_type,
                    was_skipped=True,
                )
            success = self.download(asset.download_url, target_path)
            if success and self._is_asset_complete_for_target(target_path, asset):
                logger.info("Successfully downloaded and verified %s", asset.name)
                return self.create_download_result(
                    success=True,
                    release_tag=release.tag_name,
                    file_path=target_path,
                    download_url=asset.download_url,
                    file_size=asset.size,
                    file_type=file_type,
                )
            if success:
                self.cleanup_file(target_path)
                message = "Validation failed"
                error_type = ERROR_TYPE_VALIDATION
            else:
                message = "download_file_with_retry returned False"
                error_type = ERROR_TYPE_NETWORK
            return self.create_download_result(
                success=False,
                release_tag=release.tag_name,
                file_path=target_path,
                error_message=message,
                download_url=asset.download_url,
                file_size=asset.size,
                file_type=file_type,
                is_retryable=True,
                error_type=error_type,
            )
        except (requests.RequestException, OSError, ValueError, TypeError) as exc:
            logger.exception(
                "Error downloading client app asset %s: %s", asset.name, exc
            )
            safe_path = target_path or os.path.join(self.download_dir, APP_DIR_NAME)
            if isinstance(exc, requests.RequestException):
                error_type = ERROR_TYPE_NETWORK
                is_retryable = True
            elif isinstance(exc, OSError):
                error_type = ERROR_TYPE_FILESYSTEM
                is_retryable = False
            else:
                error_type = ERROR_TYPE_VALIDATION
                is_retryable = False
            return self.create_download_result(
                success=False,
                release_tag=release.tag_name,
                file_path=str(Path(safe_path)),
                error_message=str(exc),
                download_url=getattr(asset, "download_url", None),
                file_size=getattr(asset, "size", None),
                file_type=file_type,
                is_retryable=is_retryable,
                error_type=error_type,
            )

    def is_release_complete(self, release: Release) -> bool:
        try:
            version_dir = self._resolve_release_dir(
                self._get_storage_tag_for_release(release),
                is_prerelease=self._is_client_app_prerelease(release),
                create_if_missing=False,
            )
        except ValueError:
            return False
        if not os.path.isdir(version_dir):
            return False
        expected_assets = self.get_selected_assets(release)
        if not expected_assets:
            return False
        for asset in expected_assets:
            asset_path = os.path.join(version_dir, asset.name)
            try:
                if not self._is_asset_complete_for_target(asset_path, asset):
                    return False
            except OSError:
                return False
        return True

    def cleanup_old_versions(
        self,
        keep_limit: int,
        cached_releases: list[Release] | None = None,
        keep_last_beta: bool = False,
    ) -> None:
        try:
            releases = (
                cached_releases if cached_releases is not None else self.get_releases()
            )
            if self.last_releases_fetch_failed or not releases:
                return
            self.cleanup_prerelease_directories(
                cached_releases=releases,
                keep_limit_override=keep_limit,
                keep_last_beta=keep_last_beta,
            )
        except (requests.RequestException, OSError, ValueError, TypeError) as exc:
            logger.error("Error cleaning up old client app versions: %s", exc)

    def _stable_release_sort_key(self, release: Release) -> tuple[Any, ...]:
        """Sort stable client app releases by semantic version, newest first."""
        release_tuple = self.version_manager.get_release_tuple(release.tag_name)
        published_dt = parse_iso_datetime_utc(release.published_at)
        published_ts = published_dt.timestamp() if published_dt else 0
        if release_tuple:
            max_components = 6
            normalized = tuple(release_tuple[:max_components]) + (0,) * (
                max_components - len(release_tuple)
            )
            return (1, *normalized, published_ts)
        return (0, 0, 0, 0, 0, 0, published_ts)

    def get_stable_releases_sorted(self, releases: list[Release]) -> list[Release]:
        """Return stable client app releases ordered by semantic retention order."""
        stable_releases = [
            release for release in releases if self._is_client_app_stable(release)
        ]
        stable_releases.sort(key=self._stable_release_sort_key, reverse=True)
        return stable_releases

    def cleanup_prerelease_directories(
        self,
        cached_releases: list[Release] | None = None,
        keep_limit_override: int | None = None,
        keep_last_beta: bool = False,
    ) -> None:
        """Remove client-app prereleases that are no longer retained.

        ``keep_last_beta`` is deprecated compatibility input. ``KEEP_LAST_BETA``
        controls firmware retention only and intentionally has no effect here.
        """
        del keep_last_beta
        if not cached_releases:
            return
        app_dir = os.path.join(self.download_dir, APP_DIR_NAME)
        if not self._is_safe_managed_dir(app_dir):
            return
        raw_keep = (
            keep_limit_override
            if keep_limit_override is not None
            else self.config.get("APP_VERSIONS_TO_KEEP", DEFAULT_APP_VERSIONS_TO_KEEP)
        )
        try:
            keep_limit = max(0, int(raw_keep))
        except (TypeError, ValueError):
            keep_limit = int(DEFAULT_APP_VERSIONS_TO_KEEP)

        prerelease_releases = self.handle_prereleases(cached_releases)
        if not self.last_releases_fetch_failed:
            self._reconcile_legacy_prerelease_tracking(prerelease_releases)
        stable_releases = self.get_stable_releases_sorted(cached_releases)
        if not stable_releases:
            return

        def _safe_tags(releases: list[Release], label: str) -> set[str]:
            tags: set[str] = set()
            for release in releases:
                safe = _sanitize_path_component(release.tag_name)
                if safe is None:
                    logger.warning(
                        "Skipping unsafe client app %s tag during cleanup: %s",
                        label,
                        release.tag_name,
                    )
                    continue
                tags.add(safe)
            return tags

        expected_stable = _safe_tags(stable_releases[:keep_limit], "release")
        expected_prerelease = _safe_tags(prerelease_releases, "prerelease")
        self._remove_unexpected_entries(
            app_dir, expected_stable | {APP_PRERELEASES_DIR_NAME}
        )
        prerelease_dir = os.path.join(app_dir, APP_PRERELEASES_DIR_NAME)
        if self._is_safe_managed_dir(prerelease_dir):
            self._remove_unexpected_entries(prerelease_dir, expected_prerelease)
        self._validate_latest_pointer(app_dir, expected_stable)
        if self._is_safe_managed_dir(prerelease_dir):
            self._validate_latest_pointer(prerelease_dir, expected_prerelease)

    def _remove_unexpected_entries(self, base_dir: str, allowed: set[str]) -> None:
        try:
            with os.scandir(base_dir) as it:
                entries = list(it)
        except FileNotFoundError:
            return
        for entry in entries:
            if entry.name in allowed:
                continue
            if entry.name == LATEST_POINTER_NAME:
                if entry.is_symlink():
                    continue
                logger.debug(
                    "Preserving non-symlink latest entry that may block latest pointer creation: %s",
                    entry.path,
                )
                continue
            if entry.is_symlink():
                logger.warning("Skipping symlink in client app cleanup: %s", entry.name)
                continue
            is_recognized_version = (
                entry.is_dir()
                and self.version_manager.get_release_tuple(entry.name) is not None
            )
            if not is_recognized_version:
                logger.debug(
                    "Skipping non-version entry in client app cleanup: %s",
                    entry.name,
                )
                continue
            logger.info("Removing stale client app version dir: %s", entry.name)
            _safe_rmtree(entry.path, base_dir, entry.name)

    def _validate_latest_pointer(
        self, parent_dir: str, retained_names: set[str]
    ) -> None:
        """Validate a managed latest symlink after cleanup removals.

        Removes the latest pointer via ``remove_latest_pointer`` when its target
        is missing, unsafe (absolute/traversal/nested), itself a symlink, not a
        directory (e.g. a regular file named like a retained tag), or not in the
        retained set. Never removes a non-symlink latest entry. Does not follow
        symlinks. Parent/ancestor symlink protections are delegated to
        ``remove_latest_pointer``.
        """
        link_path = os.path.join(parent_dir, LATEST_POINTER_NAME)
        if not os.path.islink(link_path):
            return
        try:
            target = os.readlink(link_path)
        except OSError:
            return
        safe_target = _sanitize_path_component(target)
        if safe_target is None or safe_target != target:
            remove_latest_pointer(parent_dir)
            return
        if safe_target not in retained_names:
            remove_latest_pointer(parent_dir)
            return
        target_path = os.path.join(parent_dir, safe_target)
        try:
            # ``exists`` would accept a regular file named like a retained tag,
            # leaving ``latest`` pointing somewhere that cannot serve as a
            # release directory. Require a directory instead.
            if os.path.islink(target_path) or not os.path.isdir(target_path):
                remove_latest_pointer(parent_dir)
        except OSError:
            remove_latest_pointer(parent_dir)

    def get_latest_release_tag(self) -> str | None:
        if os.path.exists(self.latest_release_path):
            try:
                data = self.cache_manager.read_json(self.latest_release_path) or {}
                value = data.get("latest_version")
                return value if isinstance(value, str) and value else None
            except (OSError, ValueError, json.JSONDecodeError, TypeError):
                pass
        return None

    def update_latest_release_tag(self, release_tag: str) -> bool:
        if is_snapshot_tag(release_tag):
            logger.warning(
                "Rejecting snapshot tag in latest release tracking: %s", release_tag
            )
            return False
        return self.cache_manager.atomic_write_json(
            self.latest_release_path,
            {
                "latest_version": release_tag,
                "file_type": FILE_TYPE_CLIENT_APP,
                "last_updated": datetime.now(timezone.utc).isoformat(),
            },
        )

    @staticmethod
    def _normalize_release_tuple(
        release_tuple: tuple[int, ...] | None, width: int = 6
    ) -> tuple[int, ...] | None:
        """Normalize a release tuple to a fixed-width semantic base.

        Returns ``None`` for ``None`` or empty input. Longer tuples are
        truncated to ``width`` and shorter tuples are zero-padded so that
        semantically equivalent bases (e.g. ``(2, 7)``, ``(2, 7, 0)``,
        ``(2, 7, 0, 0)``) collapse to a single comparable key. The default
        ``width`` of 6 matches the existing cleanup retention policy.
        """
        if not release_tuple:
            return None
        truncated = tuple(release_tuple[:width])
        return truncated + (0,) * (width - len(truncated))

    def _latest_stable_release_tuple(
        self, releases: list[Release]
    ) -> tuple[int, ...] | None:
        """Return the latest genuine stable release's normalized semantic base.

        Selection is deterministic and independent of input order: each
        stable release tuple is normalized to a width-6 semantic base so
        that tags like ``v2.7`` and ``v2.7.0`` compare equal. The stable
        release with the highest normalized base wins, with published_at
        and tag name as tie breakers. Returns the normalized width-6 tuple
        for the selected release, or ``None`` when no stable release is
        present.
        """
        stable_releases = [r for r in releases if self._is_client_app_stable(r)]
        if not stable_releases:
            return None

        def _key(release: Release) -> tuple[Any, ...]:
            normalized = self._normalize_release_tuple(
                self.version_manager.get_release_tuple(release.tag_name)
            )
            published_dt = parse_iso_datetime_utc(release.published_at)
            published_ts = published_dt.timestamp() if published_dt else 0
            # ``normalized or (0,...)`` collapses an unparsable stable (None)
            # and a parseable ``v0.0.0`` to the same zero tuple, so a newer
            # unparsable tag could win on the published_at tiebreak and make
            # this helper return None. Lead with ``normalized is not None`` so
            # any parseable base outranks an unparsable one before the
            # published_at tiebreak is consulted.
            return (
                normalized is not None,
                normalized or (0, 0, 0, 0, 0, 0),
                published_ts,
                release.tag_name or "",
            )

        latest = max(stable_releases, key=_key)
        return self._normalize_release_tuple(
            self.version_manager.get_release_tuple(latest.tag_name)
        )

    def _select_active_prereleases(self, releases: list[Release]) -> list[Release]:
        """Select active client-app prereleases on the single highest eligible base.

        Policy:
        - Only classified non-snapshot prereleases are considered (snapshots excluded).
        - Release tuples are compared by a shared width-6 normalized form so
          that semantically equal bases (``v2.7`` == ``v2.7.0`` ==
          ``v2.7.0.0``) collapse and compare equal.
        - When a parseable stable release exists, prerelease bases whose
          normalized base is <= the normalized stable base are discarded.
        - Every tag (open/closed/internal) on the single highest eligible
          normalized prerelease base is retained; superseded bases are
          dropped entirely.
        - When no stable release has a parseable tuple, the highest parseable
          normalized prerelease base wins.
        - When no candidate has a parseable base, all classified candidates are
          preserved so unparsable prereleases are never silently dropped.
          Unparsable candidates are never retained alongside a parseable winner
          because they cannot be assigned to that stream.
        - Output is deterministic: published_at descending with a tag-name
          tiebreak, independent of input order.
        """
        candidates = [r for r in releases if self._is_client_app_prerelease(r)]

        def _selection_sort_key(release: Release) -> tuple[Any, ...]:
            return (release.published_at or "", release.tag_name or "")

        candidates.sort(key=_selection_sort_key, reverse=True)
        if not candidates:
            return []

        latest_stable_tuple = self._latest_stable_release_tuple(releases)

        has_parseable = False
        eligible_by_base: dict[tuple[int, ...], list[Release]] = {}
        for candidate in candidates:
            clean = self.version_manager.extract_clean_version(candidate.tag_name)
            candidate_base = (
                self.version_manager.get_release_tuple(clean) if clean else None
            )
            if candidate_base is None:
                continue
            has_parseable = True
            normalized_base = self._normalize_release_tuple(candidate_base)
            if normalized_base is None:
                continue
            if (
                latest_stable_tuple is not None
                and normalized_base <= latest_stable_tuple
            ):
                continue
            eligible_by_base.setdefault(normalized_base, []).append(candidate)

        if eligible_by_base:
            winning_base = max(eligible_by_base)
            return eligible_by_base[winning_base]
        if has_parseable:
            return []
        return candidates

    def handle_prereleases(
        self,
        releases: list[Release],
        recent_commits: list[dict[str, Any]] | None = None,
    ) -> list[Release]:
        check_prereleases = self.config.get(
            "CHECK_APP_PRERELEASES", self.config.get("CHECK_PRERELEASES", False)
        )
        if not check_prereleases:
            return []
        selected = self._select_active_prereleases(releases)
        if recent_commits and selected:
            hashes = [
                commit.get("sha", "")[:7]
                for commit in recent_commits
                if commit.get("sha")
            ]
            if hashes:
                narrowed = [
                    release
                    for release in selected
                    if any(short in release.tag_name for short in hashes)
                ]
                if narrowed:
                    selected = narrowed
        return selected

    def get_latest_prerelease_tag(
        self, releases: list[Release] | None = None
    ) -> str | None:
        available = releases or self.get_releases()
        if not available:
            return None
        selected = self._select_active_prereleases(available)
        return selected[0].tag_name if selected else None

    def get_prerelease_tracking_file(self) -> str:
        return self.cache_manager.get_cache_file_path(self.latest_prerelease_file)

    def get_current_tracked_prerelease_tag(self) -> str | None:
        """Return the completed prerelease tag recorded in the legacy marker."""
        tracking_file = self.get_prerelease_tracking_file()
        if not os.path.exists(tracking_file):
            return None
        try:
            data = self.cache_manager.read_json(tracking_file)
        except (OSError, ValueError, json.JSONDecodeError, TypeError):
            return None
        if not isinstance(data, dict):
            return None
        value = data.get("latest_version")
        return value if isinstance(value, str) and value else None

    def is_prerelease_newer_than(
        self, prerelease_tag: str, baseline_tag: str | None
    ) -> bool:
        """Return whether ``prerelease_tag`` is newer than a fixed baseline."""
        if not baseline_tag:
            return True
        return self.version_manager.compare_versions(prerelease_tag, baseline_tag) > 0

    def _write_prerelease_tracking(
        self, prerelease_tag: str, *, allow_lower: bool
    ) -> bool:
        if is_snapshot_tag(prerelease_tag):
            logger.warning(
                "Rejecting snapshot tag in prerelease tracking: %s", prerelease_tag
            )
            return False
        if not allow_lower:
            current = self.get_current_tracked_prerelease_tag()
            if (
                current
                and self.version_manager.compare_versions(prerelease_tag, current) < 0
            ):
                logger.debug(
                    "Preserving higher tracked client app prerelease %s over %s",
                    current,
                    prerelease_tag,
                )
                return True
        metadata = self.version_manager.get_prerelease_metadata_from_version(
            prerelease_tag
        )
        return self.cache_manager.atomic_write_json(
            self.get_prerelease_tracking_file(),
            {
                "latest_version": prerelease_tag,
                "file_type": FILE_TYPE_CLIENT_APP_PRERELEASE,
                "last_updated": datetime.now(timezone.utc).isoformat(),
                "base_version": metadata.get("base_version", ""),
                "prerelease_type": metadata.get("prerelease_type", ""),
                "prerelease_number": metadata.get("prerelease_number", ""),
                "commit_hash": metadata.get("commit_hash", ""),
            },
        )

    def update_prerelease_tracking(self, prerelease_tag: str) -> bool:
        """Record a successfully downloaded prerelease without lowering the marker."""
        return self._write_prerelease_tracking(prerelease_tag, allow_lower=False)

    def should_download_prerelease(self, prerelease_tag: str) -> bool:
        if not self.config.get("CHECK_APP_PRERELEASES", False):
            return False
        current = self.get_current_tracked_prerelease_tag()
        if current:
            return self.is_prerelease_newer_than(prerelease_tag, current)
        return True

    def _reconcile_legacy_prerelease_tracking(
        self, active_prereleases: list[Release]
    ) -> None:
        """Remove or reconcile the legacy latest client-app prerelease file.

        Availability alone never advances the completion marker: a stale marker
        is only replaced with an active prerelease that is complete locally. If
        active prereleases exist but none completed, the previous marker is
        preserved so the next successful download remains eligible for its
        completion notification.
        """
        if not self.config.get("CHECK_APP_PRERELEASES", False):
            return
        tracking_file = self.get_prerelease_tracking_file()
        if not active_prereleases:
            if not os.path.lexists(tracking_file):
                return
            try:
                os.remove(tracking_file)
            except FileNotFoundError:
                return
            except OSError as exc:
                logger.warning(
                    "Failed to remove stale client app prerelease tracking file %s: %s",
                    os.path.basename(tracking_file),
                    exc,
                )
                return
            logger.warning(
                "Removed stale client app prerelease tracking file: %s",
                os.path.basename(tracking_file),
            )
            return
        if not os.path.lexists(tracking_file):
            return
        active_tags = {
            tag
            for release in active_prereleases
            if isinstance((tag := getattr(release, "tag_name", None)), str) and tag
        }
        if not active_tags:
            return
        current_tag = self.get_current_tracked_prerelease_tag()
        if current_tag in active_tags:
            return

        completed_active: list[Release] = []
        for release in active_prereleases:
            try:
                if self.is_release_complete(release):
                    completed_active.append(release)
            except (requests.RequestException, OSError, ValueError, TypeError):
                continue
        if not completed_active:
            logger.debug(
                "Preserving client app prerelease tracking file; no active "
                "prerelease is complete locally"
            )
            return

        def _active_sort_key(release: Release) -> tuple[str, str]:
            published = getattr(release, "published_at", None)
            tag = getattr(release, "tag_name", None)
            return (
                published if isinstance(published, str) else "",
                tag if isinstance(tag, str) else "",
            )

        newest_tag = max(completed_active, key=_active_sort_key).tag_name
        if not isinstance(newest_tag, str) or not newest_tag:
            return
        if self._write_prerelease_tracking(newest_tag, allow_lower=True):
            logger.warning(
                "Reconciled client app prerelease tracking file from %s to %s",
                current_tag or "<unreadable>",
                newest_tag,
            )
        else:
            logger.warning(
                "Failed to reconcile client app prerelease tracking file to %s",
                newest_tag,
            )

    def manage_prerelease_tracking_files(
        self, cached_releases: list[Release] | None = None
    ) -> None:
        if not self.config.get("CHECK_APP_PRERELEASES", False):
            return
        tracking_dir = os.path.dirname(self.get_prerelease_tracking_file())
        if not os.path.exists(tracking_dir):
            return
        current_releases = (
            cached_releases
            if cached_releases is not None
            else self.get_releases(limit=10)
        )
        if self.last_releases_fetch_failed:
            logger.warning(
                "Skipping client app prerelease tracking maintenance: release "
                "discovery failed"
            )
            return
        active_prereleases = self.handle_prereleases(current_releases)
        prerelease_manager = PrereleaseHistoryManager()
        current_tracking_data = [
            prerelease_manager.create_prerelease_tracking_data(
                prerelease_version=release.tag_name,
                base_version=self.version_manager.extract_clean_version(
                    release.tag_name
                )
                or "",
                expiry_hours=24,
                commit_hash=self.version_manager.get_prerelease_metadata_from_version(
                    release.tag_name
                ).get("commit_hash", ""),
            )
            for release in active_prereleases
        ]
        prerelease_manager.manage_prerelease_tracking_files(
            tracking_dir, current_tracking_data, self.cache_manager
        )
        self._reconcile_legacy_prerelease_tracking(active_prereleases)

    def validate_extraction_patterns(
        self, patterns: list[str], exclude_patterns: list[str]
    ) -> bool:
        """No-op: client app assets are downloaded as standalone files and do not support extraction."""
        del patterns, exclude_patterns
        return False

    def check_extraction_needed(
        self,
        file_path: str,
        extract_dir: str,
        patterns: list[str],
        exclude_patterns: list[str],
    ) -> bool:
        """No-op: client app assets are downloaded as standalone files and do not support extraction."""
        del file_path, extract_dir, patterns, exclude_patterns
        return False

    # ------------------------------------------------------------------
    # Snapshot debug builds (rolling "snapshot" tag on Meshtastic-Android)
    # ------------------------------------------------------------------

    @staticmethod
    def parse_snapshot_version_code(asset_name: str) -> int | None:
        """Extract the versionCode stamped on a debug APK or desktop installer."""
        if is_desktop_asset_name(asset_name):
            match = _DESKTOP_SNAPSHOT_VERSION_CODE_RE.search(asset_name)
        else:
            match = _SNAPSHOT_VERSION_CODE_RE.search(asset_name)
        return int(match.group(1)) if match else None

    @staticmethod
    def extract_snapshot_commit_sha(release: Release) -> str | None:
        """Extract the commit SHA from a snapshot release title/body/tag."""
        for source in (release.name, release.body, release.tag_name):
            if not source:
                continue
            match = _SNAPSHOT_COMMIT_SHA_RE.search(source)
            if match:
                return match.group(1)
        return None

    def _ensure_snapshot_base_dir(self) -> str:
        """Return the snapshot base dir (app/snapshots/), creating it when needed."""
        app_dir = os.path.join(self.download_dir, APP_DIR_NAME)
        snapshot_dir = os.path.join(app_dir, APP_SNAPSHOTS_DIR_NAME)
        if os.path.islink(app_dir):
            raise ValueError(f"Refusing symlinked client app dir: {app_dir}")
        if os.path.islink(snapshot_dir):
            raise ValueError(f"Refusing symlinked snapshot dir: {snapshot_dir}")
        download_root = os.path.realpath(self.download_dir)
        snapshot_real = os.path.realpath(snapshot_dir)
        try:
            if os.path.commonpath([download_root, snapshot_real]) != download_root:
                raise ValueError(
                    f"Refusing snapshot dir outside download tree: {snapshot_dir}"
                )
        except ValueError as exc:
            raise ValueError(f"Refusing unsafe snapshot dir: {snapshot_dir}") from exc
        os.makedirs(snapshot_dir, exist_ok=True)
        return snapshot_dir

    def _resolve_snapshot_dir(
        self, version_code: int, published_at: str | None = None
    ) -> str:
        """Return app/snapshots/<timestamp>-<version_code>/, creating it when needed.

        When ``published_at`` is provided (ISO 8601), the directory name is
        prefixed with ``YYYYMMDD-HHMMSS-`` for chronological visibility.
        """
        base_dir = self._ensure_snapshot_base_dir()
        dir_name = str(version_code)
        if published_at:
            try:
                dt = datetime.fromisoformat(published_at.replace("Z", "+00:00"))
                dir_name = f"{dt.strftime('%Y%m%d-%H%M%S')}-{version_code}"
            except (ValueError, TypeError):
                pass
        release_dir = os.path.join(
            base_dir,
            self._sanitize_required(dir_name, "snapshot directory name"),
        )
        if os.path.islink(release_dir):
            raise ValueError(f"Refusing symlinked snapshot release dir: {release_dir}")
        os.makedirs(release_dir, exist_ok=True)
        return release_dir

    def fetch_snapshot_release(self) -> Release | None:
        """Fetch the rolling tag and distinguish absence from a failed check."""
        self.last_snapshot_fetch_failed = False
        try:
            response = make_github_api_request(
                MESHTASTIC_CLIENT_APP_SNAPSHOT_RELEASE_URL,
                github_token=self.config.get("GITHUB_TOKEN"),
            )
            if response is None:
                raise ValueError("Snapshot request returned no response")
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("Expected a snapshot release object")
            release = create_release_from_github_data(payload)
            if release is None or not is_snapshot_tag(release.tag_name):
                raise ValueError("Invalid snapshot release payload")
            return release
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 404:
                logger.debug("Snapshot release tag not found (may not exist yet)")
                return None
            self.last_snapshot_fetch_failed = True
            logger.warning("Failed to fetch snapshot release: %s", exc)
            return None
        except (requests.RequestException, OSError, ValueError, TypeError) as exc:
            self.last_snapshot_fetch_failed = True
            logger.warning("Failed to fetch snapshot release: %s", exc)
            return None

    def handle_snapshots(self, snapshot_release: Release | None) -> Release | None:
        """Return the rolling snapshot release when it has stamped client assets."""
        if not coerce_bool(
            self.config.get("CHECK_APP_SNAPSHOTS", DEFAULT_CHECK_APP_SNAPSHOTS)
        ):
            return None
        if snapshot_release is None:
            return None
        if not is_snapshot_tag(snapshot_release.tag_name):
            return None
        has_snapshot_asset = any(
            self.parse_snapshot_version_code(asset.name) is not None
            for asset in self.get_assets(snapshot_release)
        )
        return snapshot_release if has_snapshot_asset else None

    def get_snapshot_version_code(self, release: Release) -> int | None:
        """Return the unique versionCode across snapshot assets, or None if mixed/missing."""
        vcs: set[int] = set()
        for asset in self.get_assets(release):
            vc = self.parse_snapshot_version_code(asset.name)
            if vc is not None:
                vcs.add(vc)
        if len(vcs) == 1:
            return vcs.pop()
        if len(vcs) > 1:
            logger.warning(
                "Snapshot release %s has mixed versionCodes %s; rejecting",
                release.tag_name,
                sorted(vcs),
            )
        return None

    def should_download_snapshot_asset(self, asset_name: str) -> bool:
        """Return True when a snapshot asset matches configured selections semantically.

        Applies exclusion patterns first, then delegates to
        ``_matches_snapshot_semantically`` for semantic identity matching.

        ABI matching has three states per pattern:
        - Exact ABI (e.g. arm64-v8a) → only that ABI.
        - Wildcard (glob metacharacter detected, e.g. ``*fdroid*.apk``) → all ABIs.
        - No ABI (e.g. ``app-google-release.apk``) → universal only.
        """
        if self._is_excluded(asset_name):
            return False
        return self._matches_snapshot_semantically(asset_name)

    def get_selected_snapshot_assets(self, release: Release) -> list[Asset]:
        """Return snapshot assets matching user selections with consistent versionCode."""
        if not is_snapshot_tag(release.tag_name):
            return []
        chosen_vc = self.get_snapshot_version_code(release)
        if chosen_vc is None:
            return []
        semantic_candidates = 0
        excluded_candidates = 0
        recognized_assets: list[Asset] = []
        selected: list[Asset] = []
        for asset in self.get_assets(release):
            vc = self.parse_snapshot_version_code(asset.name)
            if vc is None or vc != chosen_vc:
                continue
            recognized_assets.append(asset)
            # Check semantic match FIRST, then exclusion — so the exclusion
            # warning only fires for assets that would actually have been selected.
            if not self._matches_snapshot_semantically(asset.name):
                continue
            semantic_candidates += 1
            if self._is_excluded(asset.name):
                excluded_candidates += 1
                continue
            selected.append(asset)
        selected = self._apply_snapshot_universal_fallback(
            release, recognized_assets, selected
        )
        if (
            not selected
            and semantic_candidates > 0
            and excluded_candidates == semantic_candidates
        ):
            logger.warning(
                "All snapshot assets for versionCode %s were removed by exclusion "
                "patterns (e.g. EXCLUDE_PATTERNS contains '*debug*'). "
                "Snapshot debug builds all contain 'debug' in the filename.",
                chosen_vc,
            )
        return selected

    def _apply_snapshot_universal_fallback(
        self,
        release: Release,
        recognized_assets: list[Asset],
        selected: list[Asset],
    ) -> list[Asset]:
        """Apply exclusion-aware universal fallback to snapshot APK selection."""
        raw_selected = self.config.get("SELECTED_APP_ASSETS")
        if not raw_selected or raw_selected == ["*"]:
            return selected
        raw_patterns = [raw_selected] if isinstance(raw_selected, str) else raw_selected
        selected_names = {asset.name for asset in selected}
        android_assets = [
            asset for asset in recognized_assets if is_android_asset_name(asset.name)
        ]
        for raw_pattern in raw_patterns:
            if not isinstance(raw_pattern, str):
                continue
            pattern = raw_pattern.strip()
            if not pattern:
                continue
            pattern_id = _parse_apk_identity(pattern)
            if (
                pattern_id is None
                or pattern_id.abi is None
                or pattern_id.abi in (_ABI_WILDCARD, "universal")
            ):
                continue
            if any(
                self._pattern_matches_recognized_asset(pattern, asset)
                for asset in android_assets
            ):
                continue
            for fallback in self._find_universal_fallback_assets(
                android_assets, pattern_id
            ):
                if fallback.name in selected_names:
                    continue
                logger.warning(
                    "Selected client app pattern %s targets ABI %s for flavor %s "
                    "but matches no snapshot asset in release %s; falling back to "
                    "universal asset %s",
                    pattern,
                    pattern_id.abi,
                    pattern_id.flavor,
                    release.tag_name,
                    fallback.name,
                )
                selected.append(fallback)
                selected_names.add(fallback.name)
        return selected

    def _matches_snapshot_semantically(self, asset_name: str) -> bool:
        """Check semantic match without exclusion filtering."""
        raw_selected = self.config.get("SELECTED_APP_ASSETS")
        if raw_selected is None:
            return False
        if raw_selected == ["*"]:
            return is_client_app_asset_name(asset_name)
        expanded = expand_apk_selected_patterns(raw_selected)
        if not expanded:
            return False
        if is_desktop_asset_name(asset_name):
            # Upstream stamps every desktop installer with -<versionCode>.
            # AppImages also replace the semantic version with "snapshot".
            unstamped = _DESKTOP_SNAPSHOT_VERSION_CODE_RE.sub(r"\2", asset_name)
            stable_alias = re.sub(r"[-_]snapshot(?=[-_.])", "", unstamped, flags=re.I)
            desktop_patterns = [
                pattern for pattern in expanded if not is_android_asset_name(pattern)
            ]
            return any(
                fnmatch.fnmatchcase(asset_name.lower(), pattern.lower())
                or fnmatch.fnmatchcase(stable_alias.lower(), pattern.lower())
                or matches_selected_patterns(stable_alias, [extract_base_name(pattern)])
                for pattern in desktop_patterns
            )
        return _matches_apk_selection_semantically(asset_name, raw_selected, expanded)

    def get_snapshot_target_path(
        self,
        version_code: int,
        asset_name: str,
        *,
        create: bool = False,
        published_at: str | None = None,
    ) -> str:
        """Return the canonical download path for a snapshot asset."""
        if create:
            release_dir = self._resolve_snapshot_dir(version_code, published_at)
        else:
            base_dir = os.path.join(
                self.download_dir, APP_DIR_NAME, APP_SNAPSHOTS_DIR_NAME
            )
            # When not creating, find the existing dir matching this versionCode
            # (may have a timestamp prefix from a prior download).
            release_dir = self._find_snapshot_release_dir(base_dir, version_code)
        return os.path.join(
            release_dir, self._sanitize_required(asset_name, "snapshot asset name")
        )

    def _find_snapshot_release_dir(self, base_dir: str, version_code: int) -> str:
        """Find a managed directory without following symlinks or foreign names."""
        app_dir = os.path.dirname(base_dir)
        if (
            os.path.islink(app_dir)
            or os.path.islink(base_dir)
            or not self._is_within_download_tree(base_dir)
        ):
            raise ValueError(f"Refusing unsafe snapshot directory: {base_dir}")
        exact = os.path.join(base_dir, str(version_code))
        if os.path.islink(exact):
            raise ValueError(f"Refusing symlinked snapshot directory: {exact}")
        matches: list[str] = []
        try:
            with os.scandir(base_dir) as entries:
                for entry in entries:
                    if (
                        entry.is_dir(follow_symlinks=False)
                        and _parse_snapshot_vc_from_dirname(entry.name) == version_code
                    ):
                        matches.append(entry.name)
        except FileNotFoundError:
            pass
        if not matches:
            return exact
        newest = max(matches, key=_snapshot_dir_order_key)
        return os.path.join(base_dir, newest)

    def is_snapshot_complete(self, release: Release, version_code: int) -> bool:
        """Check selected snapshot assets only inside the managed download tree."""
        selected = self.get_selected_snapshot_assets(release)
        if not selected:
            return False
        try:
            for asset in selected:
                target = self.get_snapshot_target_path(
                    version_code, asset.name, published_at=release.published_at
                )
                if os.path.islink(target) or not self._is_asset_complete_for_target(
                    target, asset
                ):
                    return False
        except (OSError, ValueError):
            return False
        return True

    def should_process_snapshot(self, release: Release, version_code: int) -> bool:
        """Return True when the snapshot is newer than tracked OR current selected assets are incomplete."""
        if not coerce_bool(
            self.config.get("CHECK_APP_SNAPSHOTS", DEFAULT_CHECK_APP_SNAPSHOTS)
        ):
            return False
        if self.should_download_snapshot(version_code):
            return True
        return not self.is_snapshot_complete(release, version_code)

    def should_download_snapshot(self, version_code: int) -> bool:
        """Return True when version_code is newer than the tracked snapshot."""
        if not coerce_bool(
            self.config.get("CHECK_APP_SNAPSHOTS", DEFAULT_CHECK_APP_SNAPSHOTS)
        ):
            return False
        tracking_file = self.cache_manager.get_cache_file_path(
            self.latest_snapshot_file
        )
        if os.path.exists(tracking_file):
            try:
                data = self.cache_manager.read_json(tracking_file) or {}
                stored = data.get("version_code")
                if stored is not None:
                    return int(version_code) > int(stored)
            except (OSError, ValueError, json.JSONDecodeError, TypeError) as exc:
                logger.debug(
                    "Error reading snapshot tracking file %s: %s; defaulting to download",
                    tracking_file,
                    exc,
                )
                return True
        return True

    def update_snapshot_tracking(
        self, version_code: int, commit_sha: str | None = None
    ) -> bool:
        """Record the downloaded snapshot versionCode (and optional SHA) to tracking JSON."""
        tracking_file = self.cache_manager.get_cache_file_path(
            self.latest_snapshot_file
        )
        return self.cache_manager.atomic_write_json(
            tracking_file,
            {
                "version_code": version_code,
                "commit_sha": commit_sha or "",
                "file_type": FILE_TYPE_APP_SNAPSHOT,
                "last_updated": datetime.now(timezone.utc).isoformat(),
            },
        )

    def download_snapshot_asset(
        self, release: Release, asset: Asset, version_code: int
    ) -> DownloadResult:
        """Download a snapshot asset into app/snapshots/<timestamp>-<version_code>/."""
        target_path: str | None = None
        try:
            target_path = self.get_snapshot_target_path(
                version_code,
                asset.name,
                create=True,
                published_at=release.published_at,
            )
            if os.path.islink(target_path):
                raise ValueError(f"Refusing symlinked snapshot target: {target_path}")
            if self._is_asset_complete_for_target(target_path, asset):
                logger.debug(
                    "Snapshot asset %s already exists and is complete", asset.name
                )
                return self.create_download_result(
                    success=True,
                    release_tag=release.tag_name,
                    file_path=target_path,
                    download_url=asset.download_url,
                    file_size=asset.size,
                    file_type=FILE_TYPE_APP_SNAPSHOT,
                    was_skipped=True,
                )
            success = self.download(asset.download_url, target_path)
            if success and self._is_asset_complete_for_target(target_path, asset):
                logger.info("Successfully downloaded and verified %s", asset.name)
                return self.create_download_result(
                    success=True,
                    release_tag=release.tag_name,
                    file_path=target_path,
                    download_url=asset.download_url,
                    file_size=asset.size,
                    file_type=FILE_TYPE_APP_SNAPSHOT,
                )
            if success:
                self.cleanup_file(target_path)
                message, error_type = "Validation failed", ERROR_TYPE_VALIDATION
            else:
                message, error_type = (
                    "download_file_with_retry returned False",
                    ERROR_TYPE_NETWORK,
                )
            return self.create_download_result(
                success=False,
                release_tag=release.tag_name,
                file_path=target_path,
                error_message=message,
                download_url=asset.download_url,
                file_size=asset.size,
                file_type=FILE_TYPE_APP_SNAPSHOT,
                is_retryable=True,
                error_type=error_type,
            )
        except (requests.RequestException, OSError, ValueError, TypeError) as exc:
            logger.exception("Error downloading snapshot asset %s: %s", asset.name, exc)
            safe_path = target_path or os.path.join(
                self.download_dir, APP_DIR_NAME, APP_SNAPSHOTS_DIR_NAME
            )
            if isinstance(exc, requests.RequestException):
                error_type, is_retryable = ERROR_TYPE_NETWORK, True
            elif isinstance(exc, OSError):
                error_type, is_retryable = ERROR_TYPE_FILESYSTEM, False
            else:
                error_type, is_retryable = ERROR_TYPE_VALIDATION, False
            return self.create_download_result(
                success=False,
                release_tag=release.tag_name,
                file_path=str(Path(safe_path)),
                error_message=str(exc),
                download_url=getattr(asset, "download_url", None),
                file_size=getattr(asset, "size", None),
                file_type=FILE_TYPE_APP_SNAPSHOT,
                is_retryable=is_retryable,
                error_type=error_type,
            )

    def has_local_snapshot_builds(self) -> bool:
        """Return whether the managed snapshot tree contains a valid snapshot build."""
        base_dir = os.path.join(self.download_dir, APP_DIR_NAME, APP_SNAPSHOTS_DIR_NAME)
        if os.path.islink(os.path.dirname(base_dir)) or not self._is_safe_managed_dir(
            base_dir
        ):
            return False
        try:
            with os.scandir(base_dir) as entries:
                return any(
                    entry.is_dir(follow_symlinks=False)
                    and _parse_snapshot_vc_from_dirname(entry.name) is not None
                    for entry in entries
                )
        except OSError:
            return False

    def cleanup_superseded_snapshots(self) -> int:
        """Remove old snapshot dirs beyond the retention limit. Returns count deleted."""
        base_dir = os.path.join(self.download_dir, APP_DIR_NAME, APP_SNAPSHOTS_DIR_NAME)
        if os.path.islink(os.path.dirname(base_dir)) or not self._is_safe_managed_dir(
            base_dir
        ):
            return 0
        raw_keep = self.config.get(
            "APP_SNAPSHOT_VERSIONS_TO_KEEP",
            self.config.get(
                "APP_VERSIONS_TO_KEEP", DEFAULT_APP_SNAPSHOT_VERSIONS_TO_KEEP
            ),
        )
        try:
            keep_count = max(1, int(raw_keep))
        except (TypeError, ValueError):
            keep_count = DEFAULT_APP_SNAPSHOT_VERSIONS_TO_KEEP
        entries: list[tuple[int, str]] = []
        try:
            with os.scandir(base_dir) as it:
                for entry in it:
                    if not entry.is_dir() or entry.is_symlink():
                        continue
                    vc = _parse_snapshot_vc_from_dirname(entry.name)
                    if vc is None:
                        continue
                    entries.append((vc, entry.path))
        except FileNotFoundError:
            return 0

        def _retention_order(item: tuple[int, str]) -> tuple[int, int, str]:
            version_code, path = item
            timestamped, name = _snapshot_dir_order_key(os.path.basename(path))
            return (version_code, timestamped, name)

        entries.sort(key=_retention_order, reverse=True)
        deleted = 0
        for vc, path in entries[keep_count:]:
            if _safe_rmtree(path, base_dir, f"snapshot {vc}"):
                deleted += 1
                logger.info(
                    "Removed superseded snapshot build: %s", os.path.basename(path)
                )
        return deleted


def _is_supported_client_app_release(
    tag_name: str, version_manager: VersionManager | None = None
) -> bool:
    manager = version_manager or VersionManager()
    version_tuple = manager.get_release_tuple(tag_name)
    if not version_tuple:
        return True
    max_len = max(len(version_tuple), len(MIN_CLIENT_APP_TRACKED_VERSION))
    padded_version = version_tuple + (0,) * (max_len - len(version_tuple))
    padded_minimum = MIN_CLIENT_APP_TRACKED_VERSION + (0,) * (
        max_len - len(MIN_CLIENT_APP_TRACKED_VERSION)
    )
    return padded_version >= padded_minimum


def _is_client_app_prerelease_payload(release: dict[str, Any]) -> bool:
    tag_name = (release or {}).get("tag_name", "")
    if is_snapshot_tag(tag_name):
        return False
    return is_release_prerelease(
        release,
        tag_prerelease_matcher=is_client_app_prerelease_tag,
    ) or _is_client_app_prerelease_by_name(tag_name)


def is_client_app_prerelease(release: dict[str, Any]) -> bool:
    """Classify legacy release tags using the shared tracking threshold."""
    tag = (release or {}).get("tag_name", "")
    return isinstance(tag, str) and _is_client_app_prerelease_by_name(tag)
