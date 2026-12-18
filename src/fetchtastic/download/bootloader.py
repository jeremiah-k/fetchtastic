"""
Opt-in nRF52 bootloader downloads.

This module implements the smallest useful consumer of the Meshtastic
nRF52_Bootloader maintenance manifest published at
``https://api.meshtastic.org/resource/maintenanceUf2``. The manifest is the
live source of truth for the Meshtastic-maintained bootloader fork: it names
the current release tag, the asset base URL, the firmware targets that have a
BLE DFU package, and the SHA-256 digests for both the UF2 update image and
the BLE DFU zip.

Digest-to-asset correspondence (verified against published release assets):

- ``otafixByBoardId[<boardId>].sha256`` is the SHA-256 of
  ``update-<slug>_bootloader-<tag>_nosd.uf2`` for that entry's
  ``otafixBoardSlug``.
- ``otafixBleDfuByTarget[<target>].sha256`` is the SHA-256 of
  ``<slug>_bootloader-<tag>_s140_<softDevice>.zip`` for that entry.

A firmware target is downloadable only when the manifest supplies a BLE DFU
entry for it AND every board-ID entry that resolves to the target's slug
agrees on a single UF2 digest. Anything else is reported and skipped —
targets, slugs, and digests are never guessed.

Fetchtastic downloads bootloaders into ``bootloaders/<tag>/`` beside
``firmware/``; it never flashes them, never rewrites hex files, and never
touches firmware app images. The whole source is opt-in: nothing here runs unless
``CHECK_BOOTLOADERS`` is enabled or ``fetchtastic download --bootloaders``
is passed.
"""

import datetime
import fnmatch
import hashlib
import json
import os
import re
import stat
import tempfile
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, Iterator, List, Optional, Tuple
from urllib.parse import unquote, urljoin, urlsplit

import requests  # type: ignore[import-untyped]
from packaging.version import InvalidVersion, Version

from fetchtastic.constants import (
    BOOTLOADER_HTTP_MAX_RETRIES,
    BOOTLOADER_HTTP_RETRY_STATUSES,
    BOOTLOADER_TRACKING_JSON_FILE,
    BOOTLOADERS_DIR_NAME,
    DEFAULT_BACKOFF_FACTOR,
    DEFAULT_BOOTLOADER_VERSIONS_TO_KEEP,
    DEFAULT_CHECK_BOOTLOADERS,
    DEFAULT_CHUNK_SIZE,
    DEFAULT_CREATE_LATEST_SYMLINKS,
    DEFAULT_REQUEST_TIMEOUT,
    FILE_TYPE_BOOTLOADER,
    MAX_BOOTLOADER_ASSET_BYTES,
)
from fetchtastic.log_utils import logger
from fetchtastic.utils import coerce_bool

from .base import BaseDownloader
from .cache import CacheManager
from .files import (
    _is_within_base,
)
from .firmware import _resolve_extract_patterns
from .interfaces import DownloadResult
from .latest_pointer import remove_latest_pointer, update_latest_pointer

# Single safe path component: starts with an alphanumeric character, then
# only alphanumerics, dots, underscores, and hyphens. Rejects separators,
# leading dots ("." / ".."), and whitespace.
_COMPONENT_RX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

# Release tags may additionally carry "+" (build metadata). The lookahead
# requires at least one digit so pointer names like "latest" and stray
# non-tag directories never classify as tag directories.
_TAG_RX = re.compile(r"^(?=[A-Za-z0-9._+-]*\d)[A-Za-z0-9][A-Za-z0-9._+-]*$")

# Manifest asset digests are lowercase hex SHA-256.
_SHA256_RX = re.compile(r"^[0-9a-f]{64}$")

# Constructed asset names, re-checked before they ever reach the filesystem.
_UF2_NAME_RX = re.compile(
    r"^update-(?P<slug>[A-Za-z0-9][A-Za-z0-9._-]*)"
    r"_bootloader-(?P<tag>[A-Za-z0-9][A-Za-z0-9._+-]*)_nosd\.uf2$"
)
_ZIP_NAME_RX = re.compile(
    r"^(?P<slug>[A-Za-z0-9][A-Za-z0-9._-]*)"
    r"_bootloader-(?P<tag>[A-Za-z0-9][A-Za-z0-9._+-]*)_s140_"
    r"(?P<softdevice>[A-Za-z0-9][A-Za-z0-9._-]*)\.zip$"
)

# Selection patterns may carry shell wildcards; they match manifest target
# names (never paths, never asset names).
_WILDCARD_RX = re.compile(r"[*?\[\]]")

# Extensions stripped when deriving a target token from an asset-name pattern.
_KNOWN_EXTENSIONS = (
    ".factory.bin",
    ".ota.zip",
    "-ota.zip",
    ".zip",
    ".bin",
    ".uf2",
    ".hex",
    ".elf",
    ".map",
    ".json",
)

_PATTERN_PREFIX = "firmware-"


class BootloaderManifestError(ValueError):
    """Raised when the maintenance manifest is missing, malformed, or unsafe."""


class BootloaderRunState(Enum):
    """Run-scoped state of the bootloader check, mirroring the nightly states."""

    #: Default-off, not run, or nothing mapped — not a failure.
    UNCHECKED = "unchecked"
    #: Manifest fetch/validation failed; suppresses up-to-date reporting.
    CHECK_FAILED = "check_failed"
    #: Tracked tag already complete; retention/pointer repair only.
    MAINTENANCE = "maintenance"
    #: Downloaded + verified + tracking persisted; maintenance best effort.
    FINALIZED = "finalized"
    #: Attempted but not finalized; tracking/latest/cleanup deferred.
    INCOMPLETE = "incomplete"


@dataclass(frozen=True)
class BootloaderAsset:
    """One downloadable bootloader artifact with its manifest digest."""

    name: str
    url: str
    sha256: str
    kind: str  # "uf2" or "zip"


@dataclass(frozen=True)
class BootloaderTargetPlan:
    """Resolved per-target download plan."""

    target: str
    slug: str
    assets: Tuple[BootloaderAsset, ...]


@dataclass(frozen=True)
class BootloaderPlan:
    """Resolved bootloader release plan for one run."""

    tag: str
    base_url: str
    targets: Tuple[BootloaderTargetPlan, ...]
    # (pattern-or-target, reason) pairs for everything reported but skipped.
    skipped: Tuple[Tuple[str, str], ...]


def _require_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BootloaderManifestError(
            f"manifest field {field} must be a non-empty string"
        )
    return value


def _require_mapping(value: Any, field: str) -> Dict[str, Any]:
    if not isinstance(value, dict):
        raise BootloaderManifestError(f"manifest field {field} must be an object")
    return value


def _require_sha256(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _SHA256_RX.fullmatch(value):
        raise BootloaderManifestError(
            f"manifest field {field} must be a 64-character lowercase hex sha256 digest"
        )
    return value


def _require_component(value: Any, field: str) -> str:
    text = _require_str(value, field)
    if not _COMPONENT_RX.fullmatch(text):
        raise BootloaderManifestError(
            f"manifest field {field} contains an unsafe value: {text!r}"
        )
    return text


def _validate_base_url(value: Any) -> str:
    """Validate the manifest asset base URL: HTTPS, no auth, no traversal."""
    text = _require_str(value, "otafixBase")
    parts = urlsplit(text)
    if parts.scheme != "https":
        raise BootloaderManifestError("manifest otafixBase must use https")
    if not parts.netloc:
        raise BootloaderManifestError("manifest otafixBase must include a host")
    if parts.username or parts.password:
        raise BootloaderManifestError("manifest otafixBase must not embed credentials")
    if parts.query or parts.fragment:
        raise BootloaderManifestError(
            "manifest otafixBase must not include a query string or fragment"
        )
    path = unquote(parts.path)
    if any(segment in ("..", ".") for segment in path.split("/")):
        raise BootloaderManifestError(
            "manifest otafixBase contains a path traversal segment"
        )
    if any(ch.isspace() or ord(ch) < 0x20 for ch in text):
        raise BootloaderManifestError(
            "manifest otafixBase contains whitespace or control characters"
        )
    return text.rstrip("/")


def _optional_sha256(value: Any, field: str) -> Optional[str]:
    # Missing coverage is a target-level absence; malformed digests remain errors.
    return None if value is None else _require_sha256(value, field)


def _validate_digest_entry(value: Any, field: str) -> Dict[str, Any]:
    """Validate a {otafixBoardSlug, sha256, ...} entry and normalize it."""
    entry = _require_mapping(value, field)
    normalized: Dict[str, Any] = {
        "slug": _require_component(
            entry.get("otafixBoardSlug"), f"{field}.otafixBoardSlug"
        ),
        "sha256": _optional_sha256(entry.get("sha256"), f"{field}.sha256"),
    }
    # Known optional descriptive fields are type-checked when present;
    # unrecognized keys are tolerated so upstream can extend the manifest.
    ble_model = entry.get("bleModel")
    if ble_model is not None and not isinstance(ble_model, str):
        raise BootloaderManifestError(
            f"manifest field {field}.bleModel must be a string"
        )
    stock_models = entry.get("stockBleModels")
    if stock_models is not None:
        if not isinstance(stock_models, list) or not all(
            isinstance(item, str) for item in stock_models
        ):
            raise BootloaderManifestError(
                f"manifest field {field}.stockBleModels must be a list of strings"
            )
    overrides_raw = entry.get("targetOverrides")
    if overrides_raw is not None:
        overrides_map = _require_mapping(overrides_raw, f"{field}.targetOverrides")
        overrides: Dict[str, Dict[str, Optional[str]]] = {}
        for override_target, override_entry in overrides_map.items():
            override_target = _require_component(
                override_target, f"{field}.targetOverrides key"
            )
            overrides[override_target] = {
                "slug": _require_component(
                    (
                        override_entry.get("otafixBoardSlug")
                        if isinstance(override_entry, dict)
                        else None
                    ),
                    f"{field}.targetOverrides[{override_target}].otafixBoardSlug",
                ),
                "sha256": _optional_sha256(
                    (
                        override_entry.get("sha256")
                        if isinstance(override_entry, dict)
                        else None
                    ),
                    f"{field}.targetOverrides[{override_target}].sha256",
                ),
            }
        normalized["overrides"] = overrides
    return normalized


def _validate_erase_section(erase_map: Dict[str, Any], field: str) -> None:
    """
    Type-check the ``erase`` section, which Fetchtastic does not consume.

    Entries nest by family and optionally by version (``erase.nrf52."6.1.1"``),
    so validation recurses through mapping levels and checks ``fileName`` and
    ``sha256`` wherever they appear. Unknown leaf fields are tolerated.
    """
    for key, value in erase_map.items():
        key = _require_component(key, f"{field} key")
        _validate_erase_value(value, f"{field}[{key}]")


def _validate_erase_value(value: Any, field: str) -> None:
    if not isinstance(value, dict):
        raise BootloaderManifestError(f"manifest field {field} must be an object")
    file_name = value.get("fileName")
    if file_name is not None and (
        not isinstance(file_name, str) or not _COMPONENT_RX.fullmatch(file_name)
    ):
        raise BootloaderManifestError(
            f"manifest field {field}.fileName is not a safe file name"
        )
    erase_sha = value.get("sha256")
    if erase_sha is not None:
        _require_sha256(erase_sha, f"{field}.sha256")
    for child_key, child_value in value.items():
        if isinstance(child_value, dict):
            _validate_erase_value(child_value, f"{field}.{child_key}")


def validate_bootloader_manifest(raw: Any) -> Dict[str, Any]:
    """
    Strictly validate the maintenance manifest and return a normalized view.

    Only the structural fields Fetchtastic consumes are normalized; unknown
    top-level sections are tolerated for forward compatibility but are
    type-checked when they carry a documented shape (``erase``). Any type,
    shape, digest-format, or URL-safety violation raises
    :class:`BootloaderManifestError`.
    """
    if not isinstance(raw, dict):
        raise BootloaderManifestError("bootloader manifest must be a JSON object")

    version = raw.get("manifestVersion")
    if type(version) is not int or version != 1:
        raise BootloaderManifestError(
            f"unsupported bootloader manifestVersion: {version!r}"
        )

    tag = _require_str(raw.get("otafixReleaseTag"), "otafixReleaseTag")
    if not _TAG_RX.fullmatch(tag):
        raise BootloaderManifestError(f"unsafe bootloader release tag: {tag!r}")

    base_url = _validate_base_url(raw.get("otafixBase"))

    supported_raw = raw.get("otafixSupportedTargets")
    if not isinstance(supported_raw, list) or not supported_raw:
        raise BootloaderManifestError(
            "manifest field otafixSupportedTargets must be a non-empty list"
        )
    supported: List[str] = []
    for item in supported_raw:
        target = _require_component(item, "otafixSupportedTargets entry")
        if target in supported:
            raise BootloaderManifestError(f"duplicate supported target: {target}")
        supported.append(target)

    ble_raw = _require_mapping(raw.get("otafixBleDfuByTarget"), "otafixBleDfuByTarget")
    ble_by_target: Dict[str, Dict[str, Any]] = {}
    for target, entry in ble_raw.items():
        target = _require_component(target, "otafixBleDfuByTarget key")
        entry_normalized = _validate_digest_entry(
            entry, f"otafixBleDfuByTarget[{target}]"
        )
        softdevice = _require_component(
            entry.get("softDevice") if isinstance(entry, dict) else None,
            f"otafixBleDfuByTarget[{target}].softDevice",
        )
        entry_normalized["softdevice"] = softdevice
        ble_by_target[target] = entry_normalized

    by_board_raw = _require_mapping(raw.get("otafixByBoardId"), "otafixByBoardId")
    by_board_id: Dict[str, Dict[str, Any]] = {}
    for board_id, entry in by_board_raw.items():
        # Board IDs are lookup keys only (they contain spaces upstream, e.g.
        # "TRACKER L1") and never become path components, so a plain
        # non-empty string check suffices.
        board_id = _require_str(board_id, "otafixByBoardId key")
        by_board_id[board_id] = _validate_digest_entry(
            entry, f"otafixByBoardId[{board_id}]"
        )

    erase_raw = raw.get("erase")
    if erase_raw is not None:
        _validate_erase_section(_require_mapping(erase_raw, "erase"), "erase")

    return {
        "tag": tag,
        "base_url": base_url,
        "supported_targets": supported,
        "ble_by_target": ble_by_target,
        "by_board_id": by_board_id,
    }


def _strip_pattern_to_token(pattern: str) -> str:
    """Derive a target-name token from a firmware asset-name pattern."""
    token = pattern.strip().lower()
    if token.startswith(_PATTERN_PREFIX):
        token = token[len(_PATTERN_PREFIX) :]
    changed = True
    while changed and token:
        changed = False
        for extension in _KNOWN_EXTENSIONS:
            if token.endswith(extension):
                token = token[: -len(extension)]
                changed = True
                break
    return token.rstrip("-")


def match_patterns_to_targets(
    patterns: List[str], supported_targets: List[str]
) -> Tuple[List[str], List[Tuple[str, str]]]:
    """
    Map firmware-selection patterns to manifest targets.

    Matching is deterministic and conservative:

    - a pattern containing shell wildcards must fnmatch the target name;
    - otherwise the derived token must equal the target name or differ only
      by a ``-`` / ``_``-bounded prefix or suffix of it.

    Returns ``(targets, skipped)`` where ``targets`` preserves manifest order
    and ``skipped`` carries one ``(pattern, reason)`` pair for every pattern
    that matched nothing or was ambiguous across multiple targets.
    """
    matched: List[str] = []
    skipped: List[Tuple[str, str]] = []
    for pattern in patterns:
        if not isinstance(pattern, str) or not pattern.strip():
            skipped.append((str(pattern), "empty selection pattern"))
            continue
        hits = {
            target
            for target in supported_targets
            if _pattern_matches_target(pattern, target)
        }
        if not _WILDCARD_RX.search(pattern) and not _strip_pattern_to_token(
            pattern
        ).endswith("_"):
            exact = {
                t
                for t in supported_targets
                if t.lower() == _strip_pattern_to_token(pattern)
            }
            if exact:
                hits = exact
        if not hits:
            skipped.append((pattern, "matches no manifest target"))
        elif len(hits) > 1:
            skipped.append(
                (
                    pattern,
                    "ambiguous; matches multiple manifest targets: "
                    + ", ".join(sorted(hits)),
                )
            )
        else:
            target = hits.pop()
            if target not in matched:
                matched.append(target)
    # Re-order to manifest order for deterministic downloads.
    ordered = [target for target in supported_targets if target in set(matched)]
    return ordered, skipped


def _pattern_matches_target(pattern: str, target: str) -> bool:
    lowered_target = target.lower()
    if _WILDCARD_RX.search(pattern):
        return fnmatch.fnmatch(lowered_target, pattern.lower())
    token = _strip_pattern_to_token(pattern)
    if not token:
        return False
    if token.endswith("_"):
        return lowered_target.startswith(token) and len(lowered_target) > len(token)
    if lowered_target == token:
        return True
    return lowered_target.startswith(
        (token + "-", token + "_")
    ) or lowered_target.endswith(("-" + token, "_" + token))


def resolve_uf2_digest(
    manifest: Dict[str, Any], target: str, slug: str
) -> Tuple[Optional[str], str]:
    """
    Resolve the UF2 update-image digest for ``target``/``slug``.

    Candidates come from every ``otafixByBoardId`` entry whose slug equals
    ``slug`` plus any ``targetOverrides`` entry recorded for ``target``. A
    usable digest requires all candidates to agree on exactly one value and
    no override to point ``target`` at a different slug.

    Returns ``(digest, reason)``: ``digest`` is None when no trustworthy
    single digest exists, with ``reason`` explaining why.
    """
    digests: set[str] = set()
    for entry in manifest["by_board_id"].values():
        if entry["slug"] == slug:
            if entry["sha256"] is None:
                return None, f"missing UF2 digest for slug {slug!r}"
            digests.add(entry["sha256"])
        overrides = entry.get("overrides") or {}
        if target in overrides:
            override = overrides[target]
            if override["slug"] != slug:
                return (
                    None,
                    f"manifest targetOverrides map {target} to slug "
                    f"{override['slug']!r}, not {slug!r}",
                )
            if override["sha256"] is None:
                return None, f"missing UF2 override digest for {target!r}"
            digests.add(override["sha256"])
    if not digests:
        return (
            None,
            f"no otafixByBoardId entry supplies a digest for slug {slug!r}",
        )
    if len(digests) > 1:
        return (
            None,
            f"otafixByBoardId entries disagree on the UF2 digest for slug {slug!r}",
        )
    return (digests.pop(), "ok")


def build_bootloader_plan(
    manifest: Dict[str, Any], patterns: Optional[List[str]]
) -> BootloaderPlan:
    """
    Map selection patterns through the manifest into a download plan.

    Targets are downloadable only when the manifest supplies a BLE DFU entry
    (slug, softDevice, zip digest) and a single agreed UF2 digest. Everything
    else is reported under ``skipped`` and never guessed.
    """
    tag = manifest["tag"]
    base_url = manifest["base_url"]
    supported = manifest["supported_targets"]

    if patterns is None:
        return BootloaderPlan(
            tag=tag,
            base_url=base_url,
            targets=(),
            skipped=(
                ("(no firmware targets configured)", "no firmware target selection"),
            ),
        )

    matched_targets, skipped = match_patterns_to_targets(patterns, supported)
    targets: List[BootloaderTargetPlan] = []

    for target in matched_targets:
        ble_entry = manifest["ble_by_target"].get(target)
        if ble_entry is None:
            skipped.append(
                (target, "manifest supplies no BLE DFU entry for this target")
            )
            continue
        if ble_entry["sha256"] is None:
            skipped.append((target, "missing BLE DFU digest"))
            continue
        slug = ble_entry["slug"]
        softdevice = ble_entry["softdevice"]
        uf2_digest, reason = resolve_uf2_digest(manifest, target, slug)
        if uf2_digest is None:
            skipped.append((target, f"UF2 digest unresolved: {reason}"))
            continue
        uf2_name = f"update-{slug}_bootloader-{tag}_nosd.uf2"
        zip_name = f"{slug}_bootloader-{tag}_s140_{softdevice}.zip"
        uf2_match = _UF2_NAME_RX.fullmatch(uf2_name)
        zip_match = _ZIP_NAME_RX.fullmatch(zip_name)
        if uf2_match is None or uf2_match.group("slug") != slug:
            skipped.append((target, f"constructed UF2 name is unsafe: {uf2_name!r}"))
            continue
        if zip_match is None or zip_match.group("slug") != slug:
            skipped.append(
                (target, f"constructed BLE DFU name is unsafe: {zip_name!r}")
            )
            continue
        targets.append(
            BootloaderTargetPlan(
                target=target,
                slug=slug,
                assets=(
                    BootloaderAsset(
                        name=uf2_name,
                        url=f"{base_url}/{uf2_name}",
                        sha256=uf2_digest,
                        kind="uf2",
                    ),
                    BootloaderAsset(
                        name=zip_name,
                        url=f"{base_url}/{zip_name}",
                        sha256=ble_entry["sha256"],
                        kind="zip",
                    ),
                ),
            )
        )

    by_name: dict[str, set[str]] = {}
    portable_names: dict[str, str] = {}
    for target_plan in targets:
        for asset in target_plan.assets:
            # Two names differing only by case alias on common Windows and
            # macOS filesystems, even when both are distinct upstream URLs.
            prior = portable_names.setdefault(asset.name.casefold(), asset.name)
            if prior != asset.name:
                raise BootloaderManifestError(
                    f"case-insensitive bootloader asset collision: {prior}, {asset.name}"
                )
            by_name.setdefault(asset.name, set()).add(asset.sha256)
    conflicts = {name for name, digests in by_name.items() if len(digests) > 1}
    if conflicts:
        raise BootloaderManifestError(
            "conflicting digests for bootloader assets: " + ", ".join(sorted(conflicts))
        )

    return BootloaderPlan(
        tag=tag,
        base_url=base_url,
        targets=tuple(targets),
        skipped=tuple(skipped),
    )


class _BoundedAssetSession(requests.Session):
    """Do not let Requests consume redirects while preparing Response.next."""

    def resolve_redirects(self, resp: Any, req: Any, **kwargs: Any) -> Iterator[Any]:
        return iter(())


def _verified_asset(path: str, digest: str) -> bool:
    """Hash only bounded regular files; refuse links and blocking special files."""
    fd = None
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return False
        fd = os.open(
            path,
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_BINARY", 0),
        )
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BOOTLOADER_ASSET_BYTES:
            return False
        hasher = hashlib.sha256()
        with os.fdopen(fd, "rb") as stream:
            fd = None
            remaining = MAX_BOOTLOADER_ASSET_BYTES
            while chunk := stream.read(DEFAULT_CHUNK_SIZE):
                remaining -= len(chunk)
                if remaining < 0:
                    return False
                hasher.update(chunk)
        return hasher.hexdigest() == digest
    except OSError:
        return False
    finally:
        if fd is not None:
            os.close(fd)


_MANAGED_MARKER = ".fetchtastic-bootloader.json"


def _sort_release_tags_newest_first(tags: List[str]) -> List[str]:
    """
    Order release tags newest-first for retention windows.

    Version-parseable tags sort by parsed version, newest first, with the tag
    name breaking ties so the order never depends on directory scan order.
    Tags that do not parse as versions rank below every versioned tag,
    ascending by name, so retention capacity is always spent on rankable
    releases first and unrankable managed releases are removed first when
    the window is exhausted.
    """
    versioned: List[Tuple[Version, str]] = []
    unversioned: List[str] = []
    for tag in tags:
        try:
            versioned.append((Version(tag), tag))
        except InvalidVersion:
            unversioned.append(tag)
    versioned.sort(key=lambda item: (item[0], item[1]), reverse=True)
    unversioned.sort()
    return [tag for _, tag in versioned] + unversioned


class BootloaderDownloader(BaseDownloader):
    """
    Downloads and maintains verified nRF52 bootloader releases.

    Storage layout: ``bootloaders/<tag>/<asset>`` alongside ``firmware/``
    with a configurable retention window (``BOOTLOADER_VERSIONS_TO_KEEP``,
    default 1: keep only the latest tag) for exclusively managed releases, a
    ``latest`` pointer inside ``bootloaders/``, and release tracking in
    the shared cache directory.
    """

    def __init__(
        self, config: Dict[str, Any], cache_manager: Optional[CacheManager] = None
    ):
        super().__init__(config, cache_manager)

    @property
    def bootloaders_root(self) -> str:
        """Managed ``bootloaders/`` directory beside ``firmware/``."""
        return os.path.join(self.download_dir, BOOTLOADERS_DIR_NAME)

    def bootloaders_enabled(self) -> bool:
        """Return True when CHECK_BOOTLOADERS is enabled (opt-in, default off)."""
        return coerce_bool(
            self.config.get("CHECK_BOOTLOADERS", DEFAULT_CHECK_BOOTLOADERS),
            DEFAULT_CHECK_BOOTLOADERS,
        )

    def get_selection_patterns(self) -> Optional[List[str]]:
        """
        Resolve board-level target patterns for bootloader matching.

        ``SELECTED_FIRMWARE_ASSETS`` names downloaded firmware archives and
        ``EXTRACT_PATTERNS`` names the board files inside family archives, so
        both can identify manifest targets. Resolve both keys, deduplicate in
        first-seen order, and fail closed when either present key is malformed.
        Returns None when neither key is configured.
        """
        patterns: List[str] = []
        seen: set[str] = set()
        configured = False
        for key in ("SELECTED_FIRMWARE_ASSETS", "EXTRACT_PATTERNS"):
            if key not in self.config:
                continue
            raw = self.config.get(key)
            if raw is None:
                continue
            configured = True
            resolved = _resolve_extract_patterns(raw)
            if resolved is None:
                raise ValueError(
                    f"{key} has an unsupported type or mixed members; "
                    "bootloader target mapping fails closed"
                )
            for pattern in resolved:
                if pattern not in seen:
                    seen.add(pattern)
                    patterns.append(pattern)
        if not configured:
            return None
        return patterns

    def build_bootloader_plan(self, *, force_refresh: bool = False) -> BootloaderPlan:
        """Fetch + validate the manifest and map the selected targets."""
        patterns = self.get_selection_patterns()
        raw = self.cache_manager.get_bootloader_manifest(force_refresh=force_refresh)
        manifest = validate_bootloader_manifest(raw)
        return build_bootloader_plan(manifest, patterns)

    # ------------------------------------------------------------------
    # Managed path resolution
    # ------------------------------------------------------------------

    def _resolve_bootloader_target(self, tag: str, name: str, *, create: bool) -> str:
        """
        Resolve ``bootloaders/<tag>/<name>`` after safety checks.

        Mirrors the firmware-nightly resolver: tag and name must be single
        safe components, no managed ancestor may be a symlink, and the
        resolved tag directory must stay contained in the bootloaders root.
        Raises ``ValueError`` on any violation.
        """
        if not isinstance(tag, str) or not _TAG_RX.fullmatch(tag):
            raise ValueError(f"Unsafe bootloader release tag: {tag!r}")
        safe_name = self._sanitize_required(name, "bootloader asset name")
        if (
            safe_name != name
            or safe_name != os.path.basename(safe_name)
            or safe_name in ("", ".", "..")
        ):
            raise ValueError(
                f"Unsafe bootloader asset name (multi-component): {name!r}"
            )

        root = os.path.normpath(self.bootloaders_root)
        download_dir = os.path.normpath(self.download_dir)
        for ancestor in (root, download_dir):
            if os.path.islink(ancestor):
                raise ValueError(
                    f"Refusing bootloader path through symlink ancestor: {ancestor}"
                )

        tag_dir = os.path.join(root, tag)
        if os.path.islink(tag_dir):
            raise ValueError(
                f"Refusing bootloader tag directory that is a symlink: {tag_dir}"
            )

        if create:
            os.makedirs(root, exist_ok=True)
            real_root = os.path.realpath(root)
            os.makedirs(tag_dir, exist_ok=True)
            real_tag_dir = os.path.realpath(tag_dir)
        else:
            if not os.path.isdir(root):
                return os.path.join(tag_dir, safe_name)
            real_root = os.path.realpath(root)
            real_tag_dir = os.path.realpath(tag_dir)
        if not _is_within_base(real_root, real_tag_dir):
            raise ValueError(
                f"Refusing bootloader path outside managed tree: {tag_dir}"
            )

        target_path = os.path.join(tag_dir, safe_name)
        if not create and os.path.islink(target_path):
            raise ValueError(
                f"Refusing bootloader target that is a symlink: {target_path}"
            )
        return target_path

    def get_bootloader_target_path(
        self, tag: str, name: str, *, create: bool = False
    ) -> str:
        """Public wrapper around the managed-path resolver."""
        return self._resolve_bootloader_target(tag, name, create=create)

    def validate_extraction_patterns(
        self, patterns: List[str], exclude_patterns: List[str]
    ) -> bool:
        """Delegate pattern validation to the shared file operations helper.

        Bootloader assets are never extracted by Fetchtastic; this exists to
        satisfy the Downloader contract with the same semantics as the
        firmware downloader.
        """
        return self.file_operations.validate_extraction_patterns(
            patterns, exclude_patterns
        )

    def check_extraction_needed(
        self,
        file_path: str,
        extract_dir: str,
        patterns: List[str],
        exclude_patterns: List[str],
    ) -> bool:
        """Delegate the extraction check to the shared file operations helper."""
        return self.file_operations.check_extraction_needed(
            file_path, extract_dir, patterns, exclude_patterns
        )

    # ------------------------------------------------------------------
    # Bounded download with digest verification
    # ------------------------------------------------------------------

    def _download_bounded(self, url: str, temp_path: str) -> int:
        """Stream a bounded asset, closing every redirect and retry response."""
        delay = DEFAULT_BACKOFF_FACTOR
        with _BoundedAssetSession() as session:
            for attempt in range(BOOTLOADER_HTTP_MAX_RETRIES + 1):
                current_url = url
                for _ in range(11):
                    parts = urlsplit(current_url)
                    if (
                        parts.scheme != "https"
                        or not parts.hostname
                        or parts.username is not None
                        or parts.password is not None
                    ):
                        raise ValueError("unsafe bootloader asset URL")
                    response = session.request(
                        "GET",
                        current_url,
                        timeout=DEFAULT_REQUEST_TIMEOUT,
                        stream=True,
                        allow_redirects=False,
                    )
                    try:
                        if response.status_code in (301, 302, 303, 307, 308):
                            location = response.headers.get("Location")
                            if not location:
                                raise ValueError("bootloader redirect missing Location")
                            current_url = urljoin(current_url, location)
                            continue
                        if (
                            response.status_code in BOOTLOADER_HTTP_RETRY_STATUSES
                            and attempt < BOOTLOADER_HTTP_MAX_RETRIES
                        ):
                            break
                        if response.status_code != 200:
                            response.raise_for_status()
                            raise ValueError(
                                f"unexpected bootloader HTTP status {response.status_code}"
                            )
                        declared = response.headers.get("Content-Length")
                        if declared is not None:
                            try:
                                declared_bytes = int(declared)
                            except ValueError:
                                logger.debug(
                                    "Ignoring unparsable Content-Length %r", declared
                                )
                            else:
                                if declared_bytes > MAX_BOOTLOADER_ASSET_BYTES:
                                    raise ValueError(
                                        "bootloader asset exceeds the size cap"
                                    )
                        written = 0
                        with open(temp_path, "wb") as temp_file:
                            for chunk in response.iter_content(
                                chunk_size=DEFAULT_CHUNK_SIZE
                            ):
                                if not chunk:
                                    continue
                                written += len(chunk)
                                if written > MAX_BOOTLOADER_ASSET_BYTES:
                                    raise ValueError(
                                        "bootloader asset exceeded the size cap while streaming"
                                    )
                                temp_file.write(chunk)
                        return written
                    finally:
                        response.close()
                else:
                    raise ValueError("too many bootloader asset redirects")
                time.sleep(delay)
                delay *= 2
        raise RuntimeError("bootloader retry loop exhausted")

    def download_bootloader_asset(
        self, tag: str, asset: BootloaderAsset
    ) -> DownloadResult:
        """
        Download one planned bootloader asset with digest verification.

        Path safety is enforced through :meth:`_resolve_bootloader_target`.
        An already-present file is skipped only when its SHA-256 matches the
        manifest digest. New data is written to a temp file in the tag
        directory, verified, then atomically renamed into place; any failure
        removes the temp file and leaves no partial asset behind. Digest
        mismatches are non-retryable validation failures; transport failures
        are retryable.
        """
        try:
            target_path = self._resolve_bootloader_target(tag, asset.name, create=True)
        except (ValueError, OSError) as exc:
            logger.error("Unsafe bootloader path for %s: %s", asset.name, exc)
            return self.create_download_result(
                success=False,
                release_tag=tag,
                file_path=self.bootloaders_root,
                error_message=f"unsafe bootloader path: {exc}",
                download_url=asset.url,
                file_type=FILE_TYPE_BOOTLOADER,
                is_retryable=False,
                error_type=(
                    "filesystem_error"
                    if isinstance(exc, OSError)
                    else "validation_error"
                ),
            )

        # Reject any pre-existing symlink target before touching it: unlink
        # the link itself (never following it) and fail the asset so the
        # next run re-downloads from a clean state, matching the nightly
        # source's refuse-and-remove behavior.
        if os.path.islink(target_path):
            try:
                os.unlink(target_path)
            except OSError as exc:
                logger.warning(
                    "Could not remove bootloader symlink %s: %s", target_path, exc
                )
            return self.create_download_result(
                success=False,
                release_tag=tag,
                file_path=target_path,
                error_message="bootloader target is a symlink; refused and removed",
                download_url=asset.url,
                file_type=FILE_TYPE_BOOTLOADER,
                is_retryable=False,
                error_type="validation_error",
            )

        if os.path.exists(target_path):
            if not os.path.isfile(target_path):
                return self.create_download_result(
                    success=False,
                    release_tag=tag,
                    file_path=target_path,
                    download_url=asset.url,
                    file_type=FILE_TYPE_BOOTLOADER,
                    error_message="bootloader target is not a regular file",
                    error_type="filesystem_error",
                    is_retryable=False,
                )
            if _verified_asset(target_path, asset.sha256):
                logger.debug(
                    "Bootloader asset already present and verified: %s", asset.name
                )
                return self.create_download_result(
                    success=True,
                    release_tag=tag,
                    file_path=target_path,
                    download_url=asset.url,
                    file_type=FILE_TYPE_BOOTLOADER,
                    was_skipped=True,
                    error_details={"sha256": asset.sha256},
                )
            logger.warning(
                "Existing bootloader asset %s failed digest verification; re-downloading",
                asset.name,
            )
            # Retain existing bytes until a verified replacement is ready.

        temp_path = ""
        try:
            temp_fd, temp_path = tempfile.mkstemp(
                dir=os.path.dirname(target_path),
                prefix=".tmp-bootloader-",
                suffix=".part",
            )
            os.close(temp_fd)
            written = self._download_bounded(asset.url, temp_path)
        except requests.RequestException as exc:
            self._remove_temp(temp_path)
            return self.create_download_result(
                success=False,
                release_tag=tag,
                file_path=target_path,
                error_message=f"download failed: {exc}",
                download_url=asset.url,
                file_type=FILE_TYPE_BOOTLOADER,
                is_retryable=True,
                error_type="network_error",
                error_details={"sha256": asset.sha256},
            )
        except ValueError as exc:
            self._remove_temp(temp_path)
            return self.create_download_result(
                success=False,
                release_tag=tag,
                file_path=target_path,
                error_message=str(exc),
                download_url=asset.url,
                file_type=FILE_TYPE_BOOTLOADER,
                is_retryable=False,
                error_type="validation_error",
                error_details={"sha256": asset.sha256},
            )
        except OSError as exc:
            self._remove_temp(temp_path)
            return self.create_download_result(
                success=False,
                release_tag=tag,
                file_path=target_path,
                error_message=f"filesystem error while downloading: {exc}",
                download_url=asset.url,
                file_type=FILE_TYPE_BOOTLOADER,
                is_retryable=False,
                error_type="filesystem_error",
                error_details={"sha256": asset.sha256},
            )

        if not _verified_asset(temp_path, asset.sha256):
            self._remove_temp(temp_path)
            logger.error(
                "Bootloader asset %s failed SHA-256 verification; removed", asset.name
            )
            return self.create_download_result(
                success=False,
                release_tag=tag,
                file_path=target_path,
                error_message="downloaded asset failed SHA-256 verification",
                download_url=asset.url,
                file_size=written,
                file_type=FILE_TYPE_BOOTLOADER,
                is_retryable=False,
                error_type="validation_error",
                error_details={"sha256": asset.sha256},
            )

        try:
            os.replace(temp_path, target_path)
        except OSError as exc:
            self._remove_temp(temp_path)
            return self.create_download_result(
                success=False,
                release_tag=tag,
                file_path=target_path,
                error_message=f"could not install downloaded asset: {exc}",
                download_url=asset.url,
                file_size=written,
                file_type=FILE_TYPE_BOOTLOADER,
                is_retryable=False,
                error_type="filesystem_error",
                error_details={"sha256": asset.sha256},
            )
        logger.info("Downloaded bootloader asset %s", asset.name)
        return self.create_download_result(
            success=True,
            release_tag=tag,
            file_path=target_path,
            download_url=asset.url,
            file_size=written,
            file_type=FILE_TYPE_BOOTLOADER,
            error_details={"sha256": asset.sha256},
        )

    @staticmethod
    def _remove_temp(temp_path: str) -> None:
        if temp_path and os.path.exists(temp_path):
            try:
                os.unlink(temp_path)
            except OSError as exc:
                logger.warning(
                    "Could not remove bootloader temp file %s: %s", temp_path, exc
                )

    def retry_bootloader_asset(
        self, failed_result: DownloadResult
    ) -> DownloadResult:  # noqa: C901
        """
        Retry a failed bootloader asset download using its recorded metadata.

        Re-derives the managed target path from the release tag and asset
        name, refuses symlinked or escaped paths, re-downloads, and verifies
        against the manifest digest recorded in ``error_details``.
        """
        tag = failed_result.release_tag or ""
        url = failed_result.download_url
        file_path = failed_result.file_path
        details = failed_result.error_details or {}
        sha256 = details.get("sha256")
        if not isinstance(sha256, str) or not _SHA256_RX.fullmatch(sha256):
            result = self.create_download_result(
                success=False,
                release_tag=tag,
                file_path=file_path,
                download_url=url,
                file_type=FILE_TYPE_BOOTLOADER,
                error_message="retry skipped: no trusted manifest digest recorded",
                error_type="retry_failure",
                is_retryable=False,
            )
            result.retry_count = failed_result.retry_count
            result.retry_timestamp = failed_result.retry_timestamp
            return result
        name = os.path.basename(str(file_path)) if file_path else ""
        asset = BootloaderAsset(
            name=name, url=str(url) if url else "", sha256=sha256, kind=""
        )
        if not name or not url:
            result = self.create_download_result(
                success=False,
                release_tag=tag,
                file_path=file_path,
                download_url=url,
                file_type=FILE_TYPE_BOOTLOADER,
                error_message="retry skipped: missing URL or asset name",
                error_type="retry_failure",
                is_retryable=False,
            )
            result.retry_count = failed_result.retry_count
            result.retry_timestamp = failed_result.retry_timestamp
            return result
        try:
            target_path = self._resolve_bootloader_target(tag, name, create=False)
        except ValueError as exc:
            result = self.create_download_result(
                success=False,
                release_tag=tag,
                file_path=file_path,
                download_url=url,
                file_type=FILE_TYPE_BOOTLOADER,
                error_message=f"retry refused: unsafe bootloader path: {exc}",
                error_type="validation_error",
                is_retryable=False,
            )
            result.retry_count = failed_result.retry_count
            result.retry_timestamp = failed_result.retry_timestamp
            return result
        if os.path.islink(target_path):
            try:
                os.unlink(target_path)
            except OSError:
                pass
        result = self.download_bootloader_asset(tag, asset)
        if result.success and not result.was_skipped:
            result = self.create_download_result(
                success=True,
                release_tag=tag,
                file_path=str(result.file_path) if result.file_path else target_path,
                download_url=url,
                file_size=result.file_size,
                file_type=FILE_TYPE_BOOTLOADER,
                error_details={"sha256": sha256},
            )
        # Surface retry bookkeeping on the replacement result.
        result.retry_count = failed_result.retry_count + 1
        result.retry_timestamp = failed_result.retry_timestamp
        return result

    # ------------------------------------------------------------------
    # Processing decision, tracking, retention, latest pointer
    # ------------------------------------------------------------------

    def _tracking_path(self) -> str:
        return self.cache_manager.get_cache_file_path(BOOTLOADER_TRACKING_JSON_FILE)

    def get_bootloader_tracking_tag(self) -> Optional[str]:
        """Return the tracked bootloader release tag, or None when untracked."""
        try:
            data = self.cache_manager.read_json(self._tracking_path())
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        tracked = data.get("tag")
        if not isinstance(tracked, str) or not _TAG_RX.fullmatch(tracked):
            return None
        return tracked

    def should_process_bootloaders(self, plan: BootloaderPlan) -> bool:
        """
        Return True when the plan's tag differs from the tracked one or any
        planned asset is missing, unsafe, or digest-mismatched on disk.
        """
        if not plan.tag or plan.tag != self.get_bootloader_tracking_tag():
            return True
        return not self.verify_plan(plan)

    def verify_plan(self, plan: BootloaderPlan) -> bool:
        if not plan.targets:
            return False
        for target_plan in plan.targets:
            for asset in target_plan.assets:
                try:
                    target_path = self._resolve_bootloader_target(
                        plan.tag, asset.name, create=False
                    )
                except (OSError, ValueError):
                    return False
                if not _verified_asset(target_path, asset.sha256):
                    return False
        return True

    def record_managed_release(self, plan: BootloaderPlan) -> bool:
        """Record verified assets; retention never claims arbitrary directories."""
        try:
            marker = self._resolve_bootloader_target(
                plan.tag, _MANAGED_MARKER, create=False
            )
            assets = {
                asset.name: asset.sha256
                for target in plan.targets
                for asset in target.assets
            }
            existing = self._managed_assets(os.path.dirname(marker), plan.tag)
            if existing is not None:
                assets = {**existing, **assets}
                if existing == assets:
                    return True
            return self.cache_manager.atomic_write_json(
                marker, {"tag": plan.tag, "assets": assets}
            )
        except (OSError, ValueError):
            return False

    @staticmethod
    def _managed_assets(path: str, tag: str) -> Optional[Dict[str, str]]:
        """Only remove directories consisting exclusively of recorded assets."""
        try:
            marker = os.path.join(path, _MANAGED_MARKER)
            if not stat.S_ISREG(os.lstat(marker).st_mode):
                return None
            fd = os.open(
                marker,
                os.O_RDONLY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_NONBLOCK", 0),
            )
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    return None
                payload = stream.read((1 << 20) + 1)
            if len(payload) > 1 << 20:
                return None
            record = json.loads(payload)
            if not isinstance(record, dict) or record.get("tag") != tag:
                return None
            assets = record.get("assets")
            if not isinstance(assets, dict) or not assets:
                return None
            for name, digest in assets.items():
                match = _UF2_NAME_RX.fullmatch(name) or _ZIP_NAME_RX.fullmatch(name)
                if (
                    match is None
                    or match.group("tag") != tag
                    or not isinstance(digest, str)
                    or not _SHA256_RX.fullmatch(digest)
                ):
                    return None
                if not _verified_asset(os.path.join(path, name), digest):
                    return None
            return assets
        except (OSError, ValueError, TypeError):
            return None

    def update_bootloader_tracking(self, tag: str) -> bool:
        """Persist the release tag to tracking. Call only after all assets verified."""
        if not tag or not _TAG_RX.fullmatch(tag):
            return False
        return self.cache_manager.atomic_write_json(
            self._tracking_path(),
            {
                "tag": tag,
                "file_type": FILE_TYPE_BOOTLOADER,
                "last_updated": self._get_current_iso_timestamp(),
            },
        )

    def _get_current_iso_timestamp(self) -> str:
        return datetime.datetime.now(datetime.timezone.utc).isoformat()

    def _bootloader_versions_to_keep(self) -> int:
        """Resolve ``BOOTLOADER_VERSIONS_TO_KEEP`` with a minimum of 1.

        Only integer values are honored: floats would truncate silently and
        booleans would read as 1, so every non-integer type warns and falls
        back to the default. Below-minimum values fall back the same way.
        """
        raw = self.config.get(
            "BOOTLOADER_VERSIONS_TO_KEEP", DEFAULT_BOOTLOADER_VERSIONS_TO_KEEP
        )
        if isinstance(raw, bool) or not isinstance(raw, int):
            logger.warning(
                "Invalid BOOTLOADER_VERSIONS_TO_KEEP value %r, using default %s",
                raw,
                DEFAULT_BOOTLOADER_VERSIONS_TO_KEEP,
            )
            return DEFAULT_BOOTLOADER_VERSIONS_TO_KEEP
        if raw < 1:
            logger.warning(
                "BOOTLOADER_VERSIONS_TO_KEEP value %s is below the minimum of 1, "
                "using default %s",
                raw,
                DEFAULT_BOOTLOADER_VERSIONS_TO_KEEP,
            )
            return DEFAULT_BOOTLOADER_VERSIONS_TO_KEEP
        return raw

    def cleanup_superseded_bootloaders(self, current_tag: str) -> int:
        """
        Retention cleanup: remove verified, recorded releases that fall outside
        the ``BOOTLOADER_VERSIONS_TO_KEEP`` window. The tracked ``current_tag``
        release is always kept, and up to ``keep - 1`` additional newest managed
        releases survive (the default of 1 keeps only the current release).
        Leave unmarked directories and releases containing other files alone.

        Safety: symlinked managed ancestors abort the cleanup, only
        tag-shaped child directories are considered, only recorded files
        are unlinked (never recursively delete a directory), and an invalid or
        dangling ``latest`` pointer is removed. Returns the count removed.
        """
        return self.cleanup_managed_releases(
            self.download_dir, current_tag, keep=self._bootloader_versions_to_keep()
        )

    @classmethod
    def cleanup_managed_releases(
        cls,
        download_dir: str,
        current_tag: Optional[str] = None,
        keep: int = DEFAULT_BOOTLOADER_VERSIONS_TO_KEEP,
    ) -> int:
        """Remove exclusively verified managed releases.

        With ``current_tag`` given, the retention window keeps that release
        plus up to ``keep - 1`` additional newest managed releases; ``keep`` is
        clamped to a minimum of 1. Explicit clean (``current_tag=None``)
        ignores the window and removes every managed release. Both paths use
        the same ownership proof and must not claim an unrelated directory
        merely named bootloaders.
        """
        download_dir = os.path.normpath(download_dir)
        root = os.path.join(download_dir, BOOTLOADERS_DIR_NAME)
        for ancestor in (download_dir, root):
            if os.path.islink(ancestor):
                logger.warning(
                    "Refusing bootloader cleanup through symlink ancestor: %s", ancestor
                )
                return 0
        if not os.path.isdir(root):
            return 0
        try:
            if not _is_within_base(
                os.path.realpath(download_dir), os.path.realpath(root)
            ):
                return 0
        except (OSError, ValueError):
            return 0

        removed = 0
        removed_tags: set[str] = set()
        try:
            entries = list(os.scandir(root))
        except OSError as exc:
            logger.warning("Could not scan bootloader directory %s: %s", root, exc)
            return 0
        candidates: List[Tuple[str, Dict[str, str]]] = []
        for entry in entries:
            if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                continue
            if entry.name == current_tag or entry.name == "latest":
                continue
            if not _TAG_RX.fullmatch(entry.name):
                continue
            assets = cls._managed_assets(entry.path, entry.name)
            if assets is None:
                continue
            try:
                if set(os.listdir(entry.path)) != set(assets) | {_MANAGED_MARKER}:
                    continue
            except OSError as exc:
                logger.warning(
                    "Could not remove superseded bootloader release %s: %s",
                    entry.name,
                    exc,
                )
                continue
            candidates.append((entry.name, assets))

        if current_tag is None:
            removal = dict(candidates)
        else:
            ordered = _sort_release_tags_newest_first([name for name, _ in candidates])
            retain = set(ordered[: max(keep, 1) - 1])
            removal = {
                name: assets for name, assets in candidates if name not in retain
            }

        for name, assets in removal.items():
            tag_dir = os.path.join(root, name)
            # Re-verify the recorded digests immediately before unlinking: a
            # release modified after the scan is left alone instead of
            # deleted under this cleanup.
            if cls._managed_assets(tag_dir, name) != assets:
                logger.debug(
                    "Bootloader release %s changed during cleanup; leaving it alone",
                    name,
                )
                continue
            try:
                for asset_name in assets:
                    os.unlink(os.path.join(tag_dir, asset_name))
                os.unlink(os.path.join(tag_dir, _MANAGED_MARKER))
                os.rmdir(tag_dir)
            except OSError as exc:
                logger.warning(
                    "Could not remove superseded bootloader release %s: %s", name, exc
                )
                continue
            removed += 1
            removed_tags.add(name)

        # A latest pointer that survived cleanup must not dangle: remove it
        # only when its target is a release removed by this cleanup, or when
        # automatic maintenance finds its current-tag target missing.
        def _points_to_removed_release(pointed: str) -> bool:
            if not pointed:
                return False
            if pointed in removed_tags:
                return not os.path.lexists(os.path.join(root, pointed))
            if os.path.isabs(pointed):
                normalized = os.path.normpath(pointed)
                return any(
                    normalized == os.path.normpath(os.path.join(root, tag))
                    and not os.path.lexists(os.path.join(root, tag))
                    for tag in removed_tags
                )
            return False

        latest_path = os.path.join(root, "latest")
        if os.path.islink(latest_path):
            try:
                pointed = os.readlink(latest_path)
            except OSError:
                pointed = ""
            if current_tag is None:
                if _points_to_removed_release(pointed):
                    remove_latest_pointer(root)
            elif pointed == current_tag:
                if not os.path.isdir(os.path.join(root, pointed)):
                    remove_latest_pointer(root)
            elif _points_to_removed_release(pointed):
                remove_latest_pointer(root)
        elif os.path.lexists(latest_path):
            # A regular file or other non-symlink entry named "latest" is not
            # a managed pointer; leave it alone.
            pass
        return removed

    def update_latest_pointer_for_bootloaders(self, tag: str) -> bool:
        """Best-effort ``latest`` pointer update inside ``bootloaders/``."""
        if not coerce_bool(
            self.config.get("CREATE_LATEST_SYMLINKS", DEFAULT_CREATE_LATEST_SYMLINKS),
            DEFAULT_CREATE_LATEST_SYMLINKS,
        ):
            return False
        return update_latest_pointer(self.bootloaders_root, tag)
