"""
Cache Management for Fetchtastic Download Subsystem

This module provides caching infrastructure for release metadata,
commit timestamps, and other download-related data.
"""

import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import IO, Any, Callable, Optional, cast
from urllib.parse import urlencode

import requests  # type: ignore[import-untyped]

from fetchtastic.constants import (
    BOOTLOADER_HTTP_MAX_RETRIES,
    BOOTLOADER_HTTP_RETRY_STATUSES,
    BOOTLOADER_MANIFEST_CACHE_EXPIRY_SECONDS,
    BOOTLOADER_TRACKING_JSON_FILE,
    COMMIT_TIMESTAMP_CACHE_EXPIRY_HOURS,
    DEFAULT_BACKOFF_FACTOR,
    DEFAULT_REQUEST_TIMEOUT,
    FIRMWARE_NIGHTLY_BASE_URL,
    FIRMWARE_NIGHTLY_INDEX_FILENAME,
    FIRMWARE_NIGHTLY_MANIFEST_CACHE_EXPIRY_SECONDS,
    FIRMWARE_NIGHTLY_TARGET_MANIFEST_CACHE_EXPIRY_SECONDS,
    FIRMWARE_PRERELEASE_DIR_CACHE_EXPIRY_SECONDS,
    GITHUB_API_BASE,
    GITHUB_API_TIMEOUT,
    GITHUB_RELEASES_CACHE_SCHEMA_VERSION,
    HTTP_STATUS_ERROR_THRESHOLD,
    MESHTASTIC_BOOTLOADER_MANIFEST_URL,
    MESHTASTIC_GITHUB_IO_CONTENTS_URL,
    RELEASES_CACHE_EXPIRY_HOURS,
)
from fetchtastic.log_utils import logger
from fetchtastic.utils import (
    add_cache_buster,
    make_github_api_request,
    track_api_cache_hit,
    track_api_cache_miss,
)

from .files import _atomic_write, _atomic_write_json

# Nightly build-id (e.g. "2.8.1.0becda3") — same shape as
# firmware.py's _NIGHTLY_BUILD_ID_RX. Duplicated here so the cache
# module has no dependency on firmware.py (and so the URL builder can
# validate before constructing a path that would 404).
_NIGHTLY_BUILD_ID_RX = re.compile(r"^\d+\.\d+\.\d+\.[a-f0-9]{6,}$", re.IGNORECASE)
# Per-target id ("<board>-<version>.<hash>") used to validate the
# firmware-<board>-<version>.<hash>.mt.json request URL.
_NIGHTLY_TARGET_ID_RX = re.compile(
    r"^[A-Za-z0-9_.-]+-\d+\.\d+\.\d+\.[a-f0-9]{6,}$", re.IGNORECASE
)
# Retry posture for nightly.meshtastic.org fetches. Keep this short:
# transient Cloudflare/R2 blips are common, but the nightly cron
# refreshes upstream every few hours so a longer retry budget would
# just delay the obvious "no candidate published" outcome. Q4 decision:
# 1 retry on 408/429/5xx, then fail closed.
_NIGHTLY_HTTP_RETRY_STATUSES: tuple[int, ...] = (408, 429, 500, 502, 503, 504)
_NIGHTLY_HTTP_MAX_RETRIES: int = 1


def parse_iso_datetime_utc(value: Any) -> Optional[datetime]:
    """
    Parse an ISO 8601 timestamp and normalize it to UTC.

    Parameters:
        value (Any): An ISO 8601 datetime representation (commonly a string). Falsey values or unparsable values are treated as absent.

    Returns:
        A timezone-aware datetime in UTC if parsing succeeds, `None` otherwise.
    """
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


class CacheManager:
    """
    Manages caching of download-related data including releases, commit timestamps,
    and prerelease tracking information.

    Provides atomic write operations and cache expiry functionality.
    """

    def __init__(self, cache_dir: Optional[str] = None):
        """
        Initialize the CacheManager with a cache directory.

        Parameters:
            cache_dir (Optional[str]): Path to use for on-disk caches. If None, a default user cache directory is selected and created if missing.
        """
        self.cache_dir = cache_dir or self._get_default_cache_dir()
        self._ensure_cache_dir_exists()

    def get_cache_file_path(self, cache_name: str, suffix: str = ".json") -> str:
        """
        Builds the full filesystem path for a cache file located in the manager's cache directory.

        Parameters:
            cache_name (str): Base name or filename for the cache entry; may be a raw basename or already include a suffix.
            suffix (str): Suffix to ensure on the returned filename (e.g., ".json"); appended only if `cache_name` does not already end with it.

        Returns:
            str: Absolute path to the cache file within the configured cache directory.
        """
        suffix = suffix or ""
        suffix_to_append = ""
        if suffix and not cache_name.lower().endswith(suffix.lower()):
            suffix_to_append = suffix
        return os.path.join(self.cache_dir, f"{cache_name}{suffix_to_append}")

    def _get_default_cache_dir(self) -> str:
        """
        Get the platform-appropriate user cache directory for "fetchtastic".

        Returns:
            cache_dir (str): Absolute path to the user cache directory used by Fetchtastic.
        """
        import platformdirs

        # Legacy fetchtastic uses platformdirs.user_cache_dir("fetchtastic")
        # and older cache/tracking files live there; keep parity.
        return platformdirs.user_cache_dir("fetchtastic")

    def _ensure_cache_dir_exists(self) -> None:
        """
        Ensure the manager's cache directory exists, creating it if necessary.

        Raises:
            OSError: If the directory cannot be created or is otherwise inaccessible.
        """
        try:
            os.makedirs(self.cache_dir, exist_ok=True)
        except OSError as e:
            logger.error(f"Could not create cache directory {self.cache_dir}: {e}")
            raise

    def atomic_write(
        self, file_path: str, writer_func: Callable[[Any], None], suffix: str = ".tmp"
    ) -> bool:
        """
        Write content to a file atomically.

        Parameters:
            file_path (str): Destination filesystem path for the final file.
            writer_func (Callable[[Any], None]): Callable that receives an open text file-like object and writes the desired content to it.
            suffix (str): Suffix to use for the temporary working file.

        Returns:
            bool: `True` if the file was written and moved into place successfully, `False` otherwise.
        """
        return _atomic_write(file_path, writer_func, suffix)

    def atomic_write_text(self, file_path: str, content: str) -> bool:
        """
        Atomically writes the provided text to the specified file, replacing the target only after the full content has been written.

        Returns:
            `True` if the file was written and moved into place, `False` otherwise.
        """

        def _write_text_content(f: IO[str]) -> None:
            """
            Write the module's preset text content to the provided writable text file-like object.

            Parameters:
                f (IO[str]): A writable text file-like object that will receive the content. The function does not close the file.
            """
            f.write(content)

        return self.atomic_write(file_path, _write_text_content, suffix=".txt")

    def atomic_write_json(self, file_path: str, data: dict[str, Any]) -> bool:
        """
        Atomically write a mapping as JSON to the specified filesystem path.

        Returns:
            bool: `True` if the file was written successfully, `False` otherwise.
        """
        return _atomic_write_json(file_path, data)

    def read_json(self, file_path: str) -> Optional[dict[str, Any]]:
        """
        Load and parse a JSON object from the specified file path.

        Returns:
            dict: The parsed top-level JSON object as a mapping, or `None` if the file does not exist, cannot be read/decoded, or its top-level value is not a JSON object.
        """
        if not os.path.exists(file_path):
            return None

        try:
            with open(file_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if not isinstance(data, dict):
                    logger.error(
                        f"JSON file {file_path} does not contain an object at top level"
                    )
                    return None
                return cast(dict[str, Any], data)
        except (IOError, json.JSONDecodeError) as e:
            logger.error(f"Could not read JSON file {file_path}: {e}")
            return None

    def read_json_with_backward_compatibility(
        self, file_path: str, key_mapping: Optional[dict[str, str]] = None
    ) -> Optional[dict[str, Any]]:
        """
        Load a JSON object from disk and remap legacy top-level keys to new names.

        Parameters:
            file_path (str): Path to the JSON file to read.
            key_mapping (Optional[dict[str, str]]): Mapping from legacy key -> new key. For each pair, if the legacy key exists and the new key is absent, the value is copied to the new key in the returned object.

        Returns:
            Optional[dict[str, Any]]: The parsed JSON object with remapped keys, or `None` if the file could not be read or did not contain a top-level object.
        """
        data = self.read_json(file_path)
        if data is None or not key_mapping:
            return data

        normalized = data.copy()
        for legacy_key, new_key in key_mapping.items():
            if legacy_key in data and new_key not in data:
                normalized[new_key] = data[legacy_key]
        return normalized

    def read_rate_limit_summary(self, cache_file: str) -> Optional[dict[str, Any]]:
        """
        Load and parse a rate-limit summary from a JSON cache file.

        Parameters:
            cache_file (str): Path to the JSON cache file containing the rate-limit summary.

        Returns:
            dict or None: Parsed JSON object with the rate-limit summary, or `None` if the file is missing, unreadable, or malformed.
        """
        return self.read_json(cache_file)

    def cache_with_expiry(
        self, cache_file: str, data: dict[str, Any], expiry_hours: float
    ) -> bool:
        """
        Store `data` in `cache_file` along with UTC `cached_at` and `expires_at` ISO-8601 timestamps.

        Parameters:
            cache_file (str): Path to the JSON cache file to write.
            data (Dict): Value to store under the "data" key in the file.
            expiry_hours (float): Hours from now after which `expires_at` is set.

        Returns:
            bool: True if the cache file was written successfully, False otherwise.
        """
        cache_data = {
            "data": data,
            "cached_at": datetime.now(timezone.utc).isoformat(),
            "expires_at": (
                datetime.now(timezone.utc) + timedelta(hours=expiry_hours)
            ).isoformat(),
        }
        return self.atomic_write_json(cache_file, cache_data)

    def read_cache_with_expiry(self, cache_file: str) -> Optional[dict[str, Any]]:
        """
        Retrieve the cached value stored under the "data" key if the cache file exists and has not expired.

        If the cache record contains a missing or malformed "expires_at" timestamp, the entry is treated as non-expiring. If the file is missing, unreadable, or the expiry time has passed, the function returns None.

        Returns:
            The dict stored under the "data" key, or `None` if the cache is absent or expired.
        """
        cache_data = self.read_json(cache_file)
        if not cache_data:
            return None

        try:
            expires_at_str = cache_data.get("expires_at")
            if expires_at_str:
                expires_at = parse_iso_datetime_utc(expires_at_str)
                if expires_at and datetime.now(timezone.utc) > expires_at:
                    logger.debug(f"Cache expired for {cache_file}")
                    return None
        except (ValueError, TypeError):
            # If expiry is malformed, treat the entry as non-expiring (legacy tolerant) and log it for diagnostics.
            logger.debug(
                "Malformed expiry timestamp in cache file %s; treating entry as non-expiring",
                cache_file,
            )

        return cache_data.get("data")

    def _get_cached_github_data(
        self,
        cache_key: str,
        cache_file: str,
        data_field_name: str,
        fetcher_func: Callable[[], Any],
        *,
        force_refresh: bool = False,
        cache_expiry_seconds: int = FIRMWARE_PRERELEASE_DIR_CACHE_EXPIRY_SECONDS,
        path_description: str = "",
        cache_empty_results: bool = True,
    ) -> Any:
        """
        Fetch GitHub-derived data using a TTL-backed cache and update the cache on miss or expiry.

        Parameters:
            cache_key (str): Key identifying the entry inside the JSON cache file.
            cache_file (str): Path to the JSON cache file storing multiple entries.
            data_field_name (str): Field name under the cache entry where the fetched data is stored.
            fetcher_func (Callable[[], Any]): Zero-argument function that fetches fresh data from the GitHub API.
            force_refresh (bool): If True, bypass any existing cached entry and fetch fresh data.
            cache_expiry_seconds (int): Time-to-live for cache entries in seconds.
            path_description (str): Short description for logging context (e.g., "repo contents for /path").
            cache_empty_results (bool): When False, a falsy fresh result (``{}`` / ``[]`` /
                ``None``) is returned to the caller but not written to the cache. Callers whose
                "empty" means a transient state (e.g. nightly 404 "not published yet") use this
                so a later publish is observed on the next check instead of after the TTL.

        Returns:
            Any: The data returned by `fetcher_func` and stored under `data_field_name` in the cache, or an empty list on fetch/parse errors.
        """
        now = datetime.now(timezone.utc)

        cache = self.read_json(cache_file)
        if not isinstance(cache, dict):
            cache = {}

        cached = cache.get(cache_key) if not force_refresh else None
        if isinstance(cached, dict) and not force_refresh:
            data = cached.get(data_field_name)
            cached_at_raw = cached.get("cached_at")
            # With cache_empty_results=False an empty payload is a transient
            # "absent" state, never meaningful data, so a legacy cached empty
            # entry (written before that gate existed) is treated as a miss
            # and refetched instead of being served until its TTL expires.
            if data is not None and (data or cache_empty_results) and cached_at_raw:
                cached_at = parse_iso_datetime_utc(cached_at_raw)
                if cached_at:
                    age_s = (now - cached_at).total_seconds()
                    if age_s < cache_expiry_seconds:
                        logger.debug(
                            "Using cached %s (cached %.0fs ago)",
                            path_description or "data",
                            age_s,
                        )
                        return data
                    logger.debug(
                        "Cache stale for %s (age %.0fs >= %ss); refreshing",
                        path_description or "data",
                        age_s,
                        cache_expiry_seconds,
                    )

        try:
            fresh_data = fetcher_func()
            if fresh_data or cache_empty_results:
                cache[cache_key] = {
                    data_field_name: fresh_data,
                    "cached_at": now.isoformat(),
                }
                self.atomic_write_json(cache_file, cache)
            return fresh_data
        except (ValueError, KeyError, TypeError) as e:
            # Note: The specific error message will be logged by the fetcher_func
            # to maintain context about what operation failed
            logger.debug(
                "Error parsing response for %s: %s", path_description or "data", e
            )
            return []
        except requests.RequestException as exc:
            logger.debug("Could not fetch %s: %s", path_description or "data", exc)
            return []

    def get_repo_directories(
        self,
        path: str = "",
        *,
        force_refresh: bool = False,
        github_token: Optional[str] = None,
        allow_env_token: bool = True,
    ) -> list[str]:
        """
        Get directory names under the meshtastic.github.io repository path, using a short on-disk TTL cache.

        Uses cached data when fresh; queries the GitHub Contents API and updates the cache when missing or stale. On malformed responses or request failures this function returns an empty list.

        Parameters:
            path: Repository path relative to the site root (leading/trailing slashes are ignored).
            force_refresh: If True, skip the on-disk cache and fetch fresh data from the API.
            github_token: Personal access token to use for the GitHub API call; if None an environment token may be used.
            allow_env_token: Whether to allow using a token from the environment when `github_token` is not provided.

        Returns:
            list[str]: Directory names found at the requested path; empty list on error or if no directories are present.
        """
        normalized_path = (path or "").strip("/")
        cache_key = f"repo:{normalized_path or '/'}"
        cache_file = os.path.join(self.cache_dir, "prerelease_dirs.json")
        api_url = (
            f"{MESHTASTIC_GITHUB_IO_CONTENTS_URL}/{normalized_path}"
            if normalized_path
            else MESHTASTIC_GITHUB_IO_CONTENTS_URL
        )

        def fetch_directories() -> list[str]:
            """
            Extract directory names from a GitHub repository contents API response.

            Returns:
                list[str]: Directory names found in the last fetched API response; empty list if the response is not a list or contains no directories.
            """
            response = make_github_api_request(
                api_url,
                github_token=github_token,
                allow_env_token=allow_env_token,
                timeout=GITHUB_API_TIMEOUT,
            )
            contents = response.json()
            if not isinstance(contents, list):
                return []
            directories = [
                item.get("name")
                for item in contents
                if isinstance(item, dict)
                and item.get("type") == "dir"
                and item.get("name")
            ]
            return [d for d in directories if isinstance(d, str)]

        try:
            return cast(
                list[str],
                self._get_cached_github_data(
                    cache_key=cache_key,
                    cache_file=cache_file,
                    data_field_name="directories",
                    fetcher_func=fetch_directories,
                    force_refresh=force_refresh,
                    cache_expiry_seconds=FIRMWARE_PRERELEASE_DIR_CACHE_EXPIRY_SECONDS,
                    path_description=f"prerelease directories for {normalized_path or '/'}",
                ),
            )
        except (ValueError, KeyError, TypeError) as e:
            logger.error(
                "Invalid JSON or structure in GitHub response for %s: %s", api_url, e
            )
            return []

    def get_repo_contents(
        self,
        path: str = "",
        *,
        force_refresh: bool = False,
        github_token: Optional[str] = None,
        allow_env_token: bool = True,
    ) -> list[dict[str, Any]]:
        """
        Retrieve repository contents for a meshtastic.github.io path using a TTL-backed on-disk cache.

        Parameters:
            path (str): Repository path relative to the site root; leading and trailing slashes are ignored.
            force_refresh (bool): If True, bypass the on-disk cache and fetch fresh data from the GitHub API.
            github_token (Optional[str]): Personal access token to use for the GitHub API request, if provided.
            allow_env_token (bool): If True, permit using an authentication token sourced from the environment when no explicit token is provided.

        Returns:
            list[dict[str, Any]]: A list of dictionary entries as returned by the GitHub Contents API for the path. Returns an empty list if the API response is malformed, the request fails, or no entries are available.
        """
        normalized_path = (path or "").strip("/")
        cache_key = f"contents:{normalized_path or '/'}"
        cache_file = os.path.join(self.cache_dir, "repo_contents.json")
        api_url = (
            f"{MESHTASTIC_GITHUB_IO_CONTENTS_URL}/{normalized_path}"
            if normalized_path
            else MESHTASTIC_GITHUB_IO_CONTENTS_URL
        )

        def fetch_contents() -> list[dict[str, Any]]:
            """
            Fetches and returns JSON entries from a GitHub API endpoint.

            If the HTTP response body is not a JSON list, an empty list is returned. Only items that are JSON objects (mappings) are included in the result.

            Returns:
                list[dict[str, Any]]: Parsed JSON objects from the response; empty list if the response is not a JSON list.
            """
            response = make_github_api_request(
                api_url,
                github_token=github_token,
                allow_env_token=allow_env_token,
                timeout=GITHUB_API_TIMEOUT,
            )
            contents = response.json()
            if not isinstance(contents, list):
                return []
            return [c for c in contents if isinstance(c, dict)]

        try:
            return cast(
                list[dict[str, Any]],
                self._get_cached_github_data(
                    cache_key=cache_key,
                    cache_file=cache_file,
                    data_field_name="contents",
                    fetcher_func=fetch_contents,
                    force_refresh=force_refresh,
                    cache_expiry_seconds=FIRMWARE_PRERELEASE_DIR_CACHE_EXPIRY_SECONDS,
                    path_description=f"repo contents for {normalized_path or '/'}",
                ),
            )
        except (ValueError, KeyError, TypeError) as e:
            logger.error(
                "Invalid JSON or structure in GitHub response for %s: %s", api_url, e
            )
            return []

    def get_nightly_index(self, *, force_refresh: bool = False) -> dict[str, Any]:
        """
        Fetch and parse nightly.meshtastic.org/index.json.

        The nightly index is a small pointer document of shape
        ``{version, id, title, commit}``. It is replaced in place on
        every nightly cron, so enabled nightly checks should call this
        with ``force_refresh=True`` to bypass any TTL cache.

        Parameters:
            force_refresh (bool): If True, bypass the on-disk cache.

        Returns:
            dict[str, Any]: The parsed JSON document. An empty dict when
            the host returns 404 (no candidate published yet).
        """
        return self._fetch_nightly_json(
            f"{FIRMWARE_NIGHTLY_BASE_URL}/{FIRMWARE_NIGHTLY_INDEX_FILENAME}",
            force_refresh=force_refresh,
            cache_key="nightly:index",
            path_description="nightly index.json",
        )

    def get_nightly_release_manifest(
        self, version: str, *, force_refresh: bool = False
    ) -> dict[str, Any]:
        """
        Fetch firmware-<version>.<hash>.json from nightly.meshtastic.org.

        The release-level manifest lists the per-target manifests that
        belong to a single nightly build.

        Parameters:
            version (str): The nightly build id (e.g. ``"2.8.1.0becda3"``).
                Must match the strict nightly build-id regex.
            force_refresh (bool): If True, bypass the on-disk cache.

        Returns:
            dict[str, Any]: The parsed JSON document. An empty dict when
            the host returns 404.

        Raises:
            ValueError: If ``version`` is not a valid nightly build id.
        """
        if not isinstance(version, str) or not _NIGHTLY_BUILD_ID_RX.match(version):
            raise ValueError(f"Unsafe nightly version id: {version!r}")
        return self._fetch_nightly_json(
            f"{FIRMWARE_NIGHTLY_BASE_URL}/firmware-{version}.json",
            force_refresh=force_refresh,
            cache_key=f"nightly:release:{version}",
            path_description=f"nightly release manifest firmware-{version}.json",
        )

    def get_nightly_target_manifest(
        self,
        target_id: str,
        *,
        force_refresh: bool = False,
        session: Optional[requests.Session] = None,
        cache_bust: bool = False,
    ) -> dict[str, Any]:
        """
        Fetch firmware-<target_id>.mt.json from nightly.meshtastic.org.

        The per-target manifest lists build outputs (for example ``.bin``,
        ``.elf``, and ``.factory.bin``) for a single device, with their MD5
        and byte size. Not every listed build output is necessarily published
        at the nightly bucket root; the firmware downloader applies the
        nightly-publish contract when flattening these manifests.

        Parameters:
            target_id (str): ``"<board>-<build-id>"`` (e.g.
                ``"tbeam-2.8.1.0becda3"``). Must match the strict
                target-id regex to prevent path traversal.
            force_refresh (bool): If True, bypass the on-disk cache.
            session (Optional[requests.Session]): Optional shared HTTP session.
            cache_bust (bool): If True, append a unique query parameter so
                CDN edge caches are bypassed. Pair with ``force_refresh=True``
                to bypass the local TTL cache as well.

        Returns:
            dict[str, Any]: The parsed JSON document. An empty dict when
            the host returns 404.

        Raises:
            ValueError: If ``target_id`` is not a valid nightly target id.
        """
        if not isinstance(target_id, str) or not _NIGHTLY_TARGET_ID_RX.match(target_id):
            raise ValueError(f"Unsafe nightly target id: {target_id!r}")
        url = f"{FIRMWARE_NIGHTLY_BASE_URL}/firmware-{target_id}.mt.json"
        if cache_bust:
            url = add_cache_buster(url)
        return self._fetch_nightly_json(
            url,
            force_refresh=force_refresh,
            cache_key=f"nightly:target:{target_id}",
            path_description=f"nightly target manifest firmware-{target_id}.mt.json",
            session=session,
            cache_expiry_seconds=FIRMWARE_NIGHTLY_TARGET_MANIFEST_CACHE_EXPIRY_SECONDS,
        )

    def _fetch_nightly_json(
        self,
        url: str,
        *,
        force_refresh: bool,
        cache_key: str,
        path_description: str,
        session: Optional[requests.Session] = None,
        cache_expiry_seconds: int = FIRMWARE_NIGHTLY_MANIFEST_CACHE_EXPIRY_SECONDS,
    ) -> dict[str, Any]:
        """
        Fetch a JSON document from nightly.meshtastic.org through a TTL
        cache, with bounded retries.

        404 short-circuits to an empty dict: the nightly bucket is empty
        before the first nightly is published, and an absent release or
        target manifest is a normal "not yet" condition rather than an
        error. Other non-2xx responses (after retries exhaust) propagate
        as ``requests.HTTPError`` so the caller can fail closed. JSON
        decode and shape errors propagate as ``ValueError`` /
        ``TypeError`` so the orchestrator can mark the run
        ``CHECK_FAILED`` rather than treating a malformed payload as
        "no candidate published yet". ``requests.RequestException`` from
        connection / timeout failures is re-raised after the cache
        wrapper returns, so network failures aren't collapsed into the
        "empty dict" path that the 404 short-circuit uses.

        Returns:
            dict[str, Any]: Parsed JSON document, or ``{}`` on 404.
        """
        cache_file = self.get_cache_file_path("firmware_nightly")

        # _get_cached_github_data swallows ``requests.RequestException``
        # (line in its body) and ``ValueError``/``KeyError``/``TypeError``
        # (its outer except) for its historical GitHub-API behavior. For
        # nightly endpoints that swallow would misclassify both transport
        # failures and JSON decode errors as "missing payload"; capture
        # both here and re-raise after the cache wrapper returns so the
        # caller's failure semantics are correct.
        captured: list[BaseException] = []

        def fetcher() -> (
            Any
        ):  # Any: returns dict[str, Any] on success, [] on transport failure
            try:
                return self._http_get_json_with_retry(
                    url,
                    max_retries=_NIGHTLY_HTTP_MAX_RETRIES,
                    retry_statuses=_NIGHTLY_HTTP_RETRY_STATUSES,
                    session=session,
                )
            except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
                captured.append(exc)
                # Return a sentinel the wrapper will turn into []; the
                # exception is re-raised below.
                return []

        try:
            result = self._get_cached_github_data(
                cache_key=cache_key,
                cache_file=cache_file,
                data_field_name="payload",
                fetcher_func=fetcher,
                force_refresh=force_refresh,
                cache_expiry_seconds=cache_expiry_seconds,
                path_description=path_description,
                # Nightly 404s mean "not published yet" — a transient state
                # during the rolling publish — so an empty payload must not
                # be pinned for the entry's TTL. Otherwise a variant whose
                # manifest lags the release manifest stays invisible until
                # the TTL expires even though it is already live.
                cache_empty_results=False,
            )
        except (ValueError, KeyError, TypeError) as exc:
            # Last-resort safety net: a parse or shape error that
            # somehow escaped the fetcher closure. Propagate so the
            # orchestrator marks the run CHECK_FAILED rather than
            # treating a malformed payload as "no candidate published
            # yet" and skipping tracking / cleanup.
            logger.error(
                "Invalid JSON or structure in nightly response for %s: %s",
                url,
                exc,
            )
            raise

        # Captured exception (transport / decode / shape) re-raised
        # after the cache wrapper returns so the caller's failure path
        # sees the real cause, not a misleading "non-dict payload"
        # ValueError.
        if captured:
            # _get_cached_github_data stores the fetcher result before returning.
            # The [] sentinel used above therefore needs to be removed before the
            # real exception is propagated, otherwise a later cached read sees
            # the sentinel as a valid payload and masks the transport/decode cause.
            cache = self.read_json(cache_file)
            if isinstance(cache, dict) and cache.pop(cache_key, None) is not None:
                self.atomic_write_json(cache_file, cache)
            raise captured[0]

        # 404 short-circuit returns from inside the fetcher; the cache
        # wrapper then round-trips it through _get_cached_github_data.
        # A None result means "fetcher said not present" — treat as {}.
        if result is None:
            return {}
        if not isinstance(result, dict):
            raise ValueError(
                f"Unexpected non-dict nightly payload for {url}: {type(result).__name__}"
            )
        return result

    def get_bootloader_manifest(self, *, force_refresh: bool = False) -> dict[str, Any]:
        """
        Fetch and TTL-cache the nRF52 bootloader maintenance manifest.

        The manifest lives at ``MESHTASTIC_BOOTLOADER_MANIFEST_URL`` and
        changes only when upstream publishes a bootloader release, so a
        short TTL (``BOOTLOADER_MANIFEST_CACHE_EXPIRY_SECONDS``) keeps
        routine reruns on one small cached JSON document. A 404 is NOT
        short-circuited here: unlike the rolling nightly bucket, an absent
        maintenance manifest means the source itself is broken, and the
        caller must treat the resulting empty payload as a failed check.
        Transport, decode, and shape errors propagate so the orchestrator
        can mark the run check-failed instead of silently skipping.
        """
        from .bootloader import validate_bootloader_manifest

        cache_file = self.get_cache_file_path("bootloader_manifest")
        cached = self.read_json(cache_file)
        if isinstance(cached, dict) and isinstance(cached.get("manifest"), dict):
            try:
                validate_bootloader_manifest(cached["manifest"].get("payload"))
            except ValueError:
                force_refresh = True
        captured: list[BaseException] = []

        def fetcher() -> Any:
            try:
                payload = self._http_get_json_with_retry(
                    MESHTASTIC_BOOTLOADER_MANIFEST_URL,
                    max_retries=BOOTLOADER_HTTP_MAX_RETRIES,
                    retry_statuses=BOOTLOADER_HTTP_RETRY_STATUSES,
                )
                validate_bootloader_manifest(payload)
                return payload
            except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
                captured.append(exc)
                return []

        result = self._get_cached_github_data(
            cache_key="manifest",
            cache_file=cache_file,
            data_field_name="payload",
            fetcher_func=fetcher,
            force_refresh=force_refresh,
            cache_expiry_seconds=BOOTLOADER_MANIFEST_CACHE_EXPIRY_SECONDS,
            path_description="bootloader maintenance manifest",
            cache_empty_results=False,
        )

        if captured:
            # Empty failures are not cached; preserve the previous valid entry.
            raise captured[0]

        if not isinstance(result, dict):
            raise ValueError(
                "Unexpected non-dict bootloader manifest payload: "
                f"{type(result).__name__}"
            )
        return result

    @staticmethod
    def _http_get_json_with_retry(
        url: str,
        *,
        max_retries: int,
        retry_statuses: tuple[int, ...],
        session: Optional[requests.Session] = None,
    ) -> dict[str, Any]:
        """
        GET ``url`` and return the parsed JSON body.

        Special semantics:
          - 404 returns ``{}`` (caller treats it as "absent").
          - Responses in ``retry_statuses`` are retried up to
            ``max_retries`` times with exponential backoff.
          - Any other non-2xx raises ``requests.HTTPError`` after the
            retry budget is exhausted.
          - Connection / timeout errors follow the same retry budget.

        Uses ``requests.Session().request(...)`` (not the module-level
        ``requests.get``) so tests can mock a single entry point —
        ``Session.request`` — without disabling the project-wide network
        blocker in tests/conftest.py.

        A caller may pass a shared ``requests.Session`` to reuse connections
        across the release's many target-manifest requests. When no session is
        supplied, this helper owns a short-lived session and closes it on exit.
        """

        def request_json(active_session: requests.Session) -> dict[str, Any]:
            attempt = 0
            delay = DEFAULT_BACKOFF_FACTOR
            while True:
                try:
                    response = active_session.request(
                        "GET", url, timeout=DEFAULT_REQUEST_TIMEOUT
                    )
                except requests.RequestException:
                    if attempt < max_retries:
                        attempt += 1
                        time.sleep(delay)
                        delay *= 2
                        continue
                    raise

                if response.status_code == 404:
                    return {}
                if response.status_code in retry_statuses and attempt < max_retries:
                    attempt += 1
                    time.sleep(delay)
                    delay *= 2
                    continue

                if response.status_code >= HTTP_STATUS_ERROR_THRESHOLD:
                    # Non-retriable client error (or retriable but budget
                    # exhausted). Surface to the caller.
                    response.raise_for_status()
                return response.json()

        if session is not None:
            return request_json(session)
        with requests.Session() as owned_session:
            return request_json(owned_session)

    def clear_cache(self, cache_file: str) -> bool:
        """
        Delete the specified cache file from disk.

        Returns:
            True if the file was removed or did not exist, False if an error occurred.
        """
        try:
            if os.path.exists(cache_file):
                os.remove(cache_file)
            return True
        except OSError as e:
            logger.error(f"Could not clear cache file {cache_file}: {e}")
            return False

    @staticmethod
    def build_url_cache_key(url: str, params: Optional[dict[str, Any]] = None) -> str:
        """
        Create a stable cache key by appending URL-encoded query parameters to base URL.

        Parameters:
            params (Optional[dict[str, Any]]): Mapping of query parameter names
                to values; entries with value None are omitted. Pagination
                parameters like `page` and `per_page` are retained because they
                identify distinct API result sets.

        Returns:
            The original `url` if `params` is None or contains no non-None values,
            otherwise, `url` followed by `?` and URL-encoded parameters.
        """
        if not params:
            return url
        filtered = {k: v for k, v in params.items() if v is not None}
        if not filtered:
            return url
        # Sort by key to ensure deterministic cache keys regardless of dict insertion order
        sorted_items = sorted(filtered.items())
        return f"{url}?{urlencode(sorted_items)}"

    def _get_releases_cache_file(self) -> str:
        """
        Selects the releases cache file path, preferring the current primary file and falling back to a legacy filename when appropriate.

        Returns:
            str: Path to the chosen releases cache file. Returns the primary "releases.json" path if it exists or if the legacy "releases_cache.json" does not exist; otherwise returns the legacy path.
        """
        primary = os.path.join(self.cache_dir, "releases.json")
        legacy = os.path.join(self.cache_dir, "releases_cache.json")
        return (
            primary if os.path.exists(primary) or not os.path.exists(legacy) else legacy
        )

    def read_releases_cache_entry(
        self, url_cache_key: str, *, expiry_seconds: int
    ) -> Optional[list[dict[str, Any]]]:
        """
        Read a cached GitHub releases entry for a specific request key, validating expiry.

        Reads the multi-entry releases cache and returns the stored releases list if the
        entry for `url_cache_key` exists, is well-formed, and its cached timestamp is newer than
        `expiry_seconds` ago.

        Cache file schema:
          { "<url>?per_page=n": {
              "releases": [...],
              "cached_at": "<iso-8601 UTC>",
              "schema_version": "1.0"
            }, ...
          }

        Parameters:
            url_cache_key (str): The stable cache key for the request (typically a URL with query).
            expiry_seconds (int): Maximum allowed age of the cache entry in seconds.

        Returns:
            Optional[list[dict[str, Any]]]: The cached `releases` list if present and not expired, `None` otherwise.
        """
        cache_file = self._get_releases_cache_file()
        cache = self.read_json(cache_file)
        if not isinstance(cache, dict):
            track_api_cache_miss()
            return None

        now = datetime.now(timezone.utc)

        entry = cache.get(url_cache_key)
        if not isinstance(entry, dict):
            track_api_cache_miss()
            return None

        cached_at_raw = entry.get("cached_at")
        releases = entry.get("releases")
        if not cached_at_raw or not isinstance(releases, list):
            track_api_cache_miss()
            return None

        cached_at = parse_iso_datetime_utc(cached_at_raw)
        if not cached_at:
            track_api_cache_miss()
            return None

        age_s = (now - cached_at).total_seconds()
        if age_s >= expiry_seconds:
            logger.debug(
                "Releases cache expired for %s (age %.0fs >= %ss)",
                url_cache_key,
                age_s,
                expiry_seconds,
            )
            track_api_cache_miss()
            return None

        schema_version = entry.get("schema_version")
        if schema_version != GITHUB_RELEASES_CACHE_SCHEMA_VERSION:
            logger.debug(
                "Releases cache schema version mismatch for %s: expected %s, got %s",
                url_cache_key,
                GITHUB_RELEASES_CACHE_SCHEMA_VERSION,
                schema_version,
            )
            track_api_cache_miss()
            return None

        for idx, release in enumerate(releases):
            if not self._validate_release_entry(release, idx, url_cache_key):
                logger.warning(
                    "Releases cache for %s has at least one invalid entry (at index %d); forcing refresh",
                    url_cache_key,
                    idx,
                )
                track_api_cache_miss()
                return None

        track_api_cache_hit()
        return releases

    @staticmethod
    def _normalize_release_for_comparison(release: dict[str, Any]) -> dict[str, Any]:
        """
        Normalize a release object for cache comparison by excluding dynamic fields.

        Only includes fields that matter for detecting actual release changes:
        - tag_name (release identifier)
        - prerelease (release type)
        - published_at (release date)
        - name, body (release metadata)
        Excludes assets which may contain dynamic URLs/timestamps.

        Parameters:
            release (dict[str, Any]): Raw release object from GitHub API.

        Returns:
            dict[str, Any]: Normalized release with only stable fields.
        """
        return {
            "tag_name": release.get("tag_name"),
            "prerelease": release.get("prerelease"),
            "published_at": release.get("published_at"),
            "name": release.get("name"),
            "body": release.get("body"),
        }

    @staticmethod
    def _validate_release_entry(
        release: dict[str, Any], index: int, context: str
    ) -> bool:
        """
        Determine whether a cached release entry contains the required fields with the correct types.

        Logs a debug message describing the first validation failure encountered to aid debugging.

        Parameters:
            release (dict[str, Any]): Release entry to validate.
            index (int): Position of the entry in its container (used in log messages).
            context (str): Context identifier for log messages (e.g., cache key or filename).

        Returns:
            True if `release` is a dict containing a non-empty `tag_name` (str), a `prerelease` (bool),
            and an optional `published_at` that is either `None` or a `str`; `False` otherwise.
        """
        if not isinstance(release, dict):
            logger.debug(
                "Invalid release entry at index %d in %s: not a dict (%s)",
                index,
                context,
                type(release).__name__,
            )
            return False

        tag_name = release.get("tag_name")
        if not isinstance(tag_name, str) or not tag_name:
            logger.debug(
                "Invalid release entry at index %d in %s: missing or invalid tag_name (%s)",
                index,
                context,
                type(tag_name).__name__ if tag_name is not None else "None",
            )
            return False

        prerelease = release.get("prerelease")
        if not isinstance(prerelease, bool):
            logger.debug(
                "Invalid release entry at index %d in %s (tag=%s): "
                "prerelease is not bool (%s)",
                index,
                context,
                tag_name,
                type(prerelease).__name__ if prerelease is not None else "None",
            )
            return False

        published_at = release.get("published_at")
        if published_at is not None and not isinstance(published_at, str):
            logger.debug(
                "Invalid release entry at index %d in %s (tag=%s): "
                "published_at is not string (%s)",
                index,
                context,
                tag_name,
                type(published_at).__name__,
            )
            return False

        return True

    def write_releases_cache_entry(
        self, url_cache_key: str, releases: list[dict[str, Any]]
    ) -> None:
        """
        Store a list of GitHub release objects in the releases cache under a URL-derived key.

        Prunes expired or mismatched-schema entries from the releases cache file, then writes the provided list under `url_cache_key`, recording the current UTC timestamp as `cached_at` and the module's `schema_version` for the entry.

        Parameters:
            url_cache_key (str): Stable cache key derived from the request URL and parameters.
            releases (list[dict[str, Any]]): List of release objects (GitHub release-like dicts) to persist in the cache.
        """
        cache_file = self._get_releases_cache_file()
        raw_cache = self.read_json(cache_file) or {}

        # Prune expired entries and outdated schema versions from the entire file
        # before adding the new entry to keep the cache file clean and compact.
        cache = self.prune_cache_data(
            raw_cache,
            expiry_seconds=RELEASES_CACHE_EXPIRY_HOURS * 3600,
            schema_version=GITHUB_RELEASES_CACHE_SCHEMA_VERSION,
        )

        old_releases = cache.get(url_cache_key, {}).get("releases")

        now = datetime.now(timezone.utc)

        # Normalize releases for comparison (exclude dynamic fields like asset URLs)
        old_normalized = (
            [
                self._normalize_release_for_comparison(r)
                for r in old_releases
                if isinstance(r, dict)
            ]
            if isinstance(old_releases, list)
            else None
        )
        new_normalized = [
            self._normalize_release_for_comparison(r)
            for r in releases
            if isinstance(r, dict)
        ]

        # Log comparison details
        if old_normalized is not None:
            old_tags = {r.get("tag_name") for r in old_normalized}
            new_tags = {r.get("tag_name") for r in new_normalized}
            tags_equal = old_tags == new_tags
            normalized_equal = old_normalized == new_normalized

            logger.debug(
                "Cache comparison for %s: old=%d, new=%d, tags_equal=%s, normalized_equal=%s",
                url_cache_key,
                len(old_normalized),
                len(new_normalized),
                tags_equal,
                normalized_equal,
            )
        else:
            logger.debug(
                "First cache write for %s: %d releases",
                url_cache_key,
                len(new_normalized),
            )

        is_unchanged = old_normalized == new_normalized

        cache[url_cache_key] = {
            "releases": releases,
            "cached_at": now.isoformat(),
            "schema_version": GITHUB_RELEASES_CACHE_SCHEMA_VERSION,
        }
        if self.atomic_write_json(cache_file, cache):
            if is_unchanged:
                logger.debug(
                    "Extended releases cache freshness for %s (total %d cache entries)",
                    url_cache_key,
                    len(cache),
                )
            else:
                logger.debug(
                    "Saved %d releases to cache entry for %s (total %d cache entries)",
                    len(releases),
                    url_cache_key,
                    len(cache),
                )

    def clear_all_caches(self) -> bool:
        """
        Removes cached `.json` and `.tmp` files, preserving verified bootloader tracking.

        Returns:
            bool: `True` if all targeted files were removed successfully or none were present, `False` if the directory could not be accessed or any removal failed.
        """
        try:
            with os.scandir(self.cache_dir) as it:
                for entry in it:
                    # Tracking is verified local state, not fetched HTTP data.
                    if entry.name == BOOTLOADER_TRACKING_JSON_FILE:
                        continue
                    if entry.name.endswith((".json", ".tmp")):
                        try:
                            os.remove(entry.path)
                        except OSError as e:
                            logger.error(
                                f"Could not remove cache file {entry.name}: {e}"
                            )
                            return False
            return True
        except OSError as e:
            logger.error(f"Could not clear cache directory {self.cache_dir}: {e}")
            return False

    def atomic_write_with_timestamp(
        self, file_path: str, data: dict[str, Any], timestamp_key: str = "last_updated"
    ) -> bool:
        """
        Write JSON data to a file atomically and add a UTC ISO 8601 timestamp under the given key.

        Parameters:
            data (dict[str, Any]): Mapping to serialize into JSON file; a shallow copy is made before adding the timestamp.
            timestamp_key (str): Key under which the current UTC ISO 8601 timestamp will be inserted; default is "last_updated".

        Returns:
            bool: `True` if the file was written and moved into place successfully, `False` otherwise.
        """
        # Add timestamp to data
        data_with_timestamp = data.copy()
        data_with_timestamp[timestamp_key] = datetime.now(timezone.utc).isoformat()

        return self.atomic_write_json(file_path, data_with_timestamp)

    def clear_releases_cache(self) -> bool:
        """
        Clear releases cache file.

        Returns:
            bool: `True` if the cache file was removed or did not exist, `False` if the operation failed.
        """
        cache_file = self._get_releases_cache_file()
        return self.clear_cache(cache_file)

    def read_with_expiry(
        self, file_path: str, expiry_hours: float
    ) -> Optional[dict[str, Any]]:
        """
        Validate a JSON cache file against an expiry period and return its parsed contents when valid.

        If present, one of the keys "last_updated", "timestamp", or "cached_at" is parsed as an ISO-8601 UTC timestamp; the cache is considered expired when that timestamp is more than expiry_hours in the past. If no timestamp key is present the cache is treated as valid. If the file is missing, unreadable, or the timestamp is missing/malformed or indicates expiry, the function returns None.

        Parameters:
            file_path (str): Path to the JSON cache file.
            expiry_hours (float): Age in hours after which the cached entry is considered expired.

        Returns:
            Optional[dict[str, Any]]: The parsed cache dictionary if present and not expired, `None` otherwise.
        """
        cache_data = self.read_json(file_path)
        if not cache_data:
            return None

        ts_key = None
        for candidate in ("last_updated", "timestamp", "cached_at"):
            if candidate in cache_data:
                ts_key = candidate
                break

        if ts_key:
            try:
                ts_val = parse_iso_datetime_utc(cache_data[ts_key])
                if ts_val is None:
                    return None
                if datetime.now(timezone.utc) - ts_val > timedelta(hours=expiry_hours):
                    return None
            except (ValueError, TypeError):
                return None

        return cache_data

    def migrate_legacy_cache_file(
        self,
        legacy_file_path: str,
        new_file_path: str,
        legacy_to_new_mapping: dict[str, str],
    ) -> bool:
        """
        Migrate a legacy cache file to the new cache format by remapping keys and atomically writing the result.

        Parameters:
            legacy_file_path (str): Path to the existing legacy cache file to read.
            new_file_path (str): Destination path for the migrated cache file.
            legacy_to_new_mapping (dict[str, str]): Mapping from legacy key names to new key names; keys present in the legacy file will be copied into the new file under their mapped names when the target name is not already present.

        Returns:
            bool: `True` if the migration wrote the new cache file successfully; `False` if the legacy file was missing, the migration failed, or an error occurred.
        """
        try:
            # Read legacy file
            legacy_data = self.read_json(legacy_file_path)
            if not legacy_data:
                return False

            # Apply mapping
            new_data = legacy_data.copy()
            for legacy_key, new_key in legacy_to_new_mapping.items():
                if legacy_key in legacy_data and new_key not in new_data:
                    new_data[new_key] = legacy_data[legacy_key]

            # Write new file atomically
            success = self.atomic_write_with_timestamp(new_file_path, new_data)

            if success:
                logger.info(
                    f"Successfully migrated legacy cache from {legacy_file_path} to {new_file_path}"
                )
            else:
                logger.error(
                    f"Failed to migrate cache from {legacy_file_path} to {new_file_path}"
                )

            return success

        except (
            IOError,
            OSError,
            json.JSONDecodeError,
            UnicodeDecodeError,
            TypeError,
        ) as e:
            logger.error(
                "Error migrating legacy cache file from %s to %s: %s",
                legacy_file_path,
                new_file_path,
                e,
            )
            return False

    def get_cache_expiry_timestamp(self, expiry_hours: float) -> str:
        """
        Compute the UTC expiry timestamp for a cache entry expiry_hours hours from now.

        Parameters:
            expiry_hours (float): Number of hours from now when the cache should expire.

        Returns:
            str: Expiry timestamp in UTC as an ISO 8601 formatted string.
        """
        return (datetime.now(timezone.utc) + timedelta(hours=expiry_hours)).isoformat()

    def validate_cache_format(
        self, cache_data: dict[str, Any], required_keys: list[str]
    ) -> bool:
        """
        Ensure a cache mapping contains the specified top-level keys.

        Logs a warning for the first missing key encountered.

        Returns:
            `True` if every key in `required_keys` exists in `cache_data`, `False` otherwise.
        """
        for key in required_keys:
            if key not in cache_data:
                logger.warning(f"Missing required key in cache data: {key}")
                return False
        return True

    def prune_cache_data(
        self,
        cache: dict[str, Any],
        expiry_seconds: float,
        *,
        schema_version: Optional[str] = None,
    ) -> dict[str, Any]:
        """
        Return a new mapping containing only cache entries that are parseable, not expired, and that match an optional schema version.

        Supported entry formats:
        - Object form: {"cached_at": "<iso>", "schema_version": "<ver>", ...}
        - List form (legacy): [data, "<cached_at_iso>"]
        - Legacy dict form: {"timestamp": "<iso>", "cached_at": "<iso>"}

        Parameters:
            cache (dict[str, Any]): Mapping of cache keys to cache entries to be pruned.
            expiry_seconds (float): Maximum allowed age of an entry in seconds; entries with age greater than or equal to this value are removed.
            schema_version (Optional[str]): If provided, only entries whose "schema_version" equals this value are retained; entries missing or with a different schema version are removed.

        Returns:
            dict[str, Any]: A new mapping containing only entries that are parseable, whose "cached_at" can be parsed as a UTC datetime, are younger than `expiry_seconds`, and (when `schema_version` is provided) have a matching schema version.
        """
        now = datetime.now(timezone.utc)
        keep: dict[str, Any] = {}

        for key, entry in cache.items():
            cached_at_str = None
            entry_schema = None

            if isinstance(entry, dict):
                cached_at_str = entry.get("cached_at")
                entry_schema = entry.get("schema_version")
            elif isinstance(entry, (list, tuple)) and len(entry) == 2:
                # [data, cached_at]
                cached_at_str = entry[1]

            if not cached_at_str:
                logger.debug("Pruning entry without cached_at timestamp: %s", key)
                continue

            cached_at = parse_iso_datetime_utc(cached_at_str)
            if not cached_at:
                logger.debug("Pruning entry with unparsable cached_at: %s", key)
                continue

            # Check expiry
            age_s = (now - cached_at).total_seconds()
            if age_s >= expiry_seconds:
                continue

            # Check schema version if provided
            if schema_version is not None:
                if entry_schema is None:
                    logger.debug("Pruning entry without schema_version: %s", key)
                    continue
                if entry_schema != schema_version:
                    logger.debug(
                        "Pruning entry with mismatched schema %s != %s: %s",
                        entry_schema,
                        schema_version,
                        key,
                    )
                    continue

            keep[key] = entry

        return keep

    def read_commit_timestamp_cache(self) -> dict[str, list[str]]:
        """
        Load and return non-expired commit timestamp entries from the on-disk cache.

        Reads commit_timestamps.json, filters out entries older than
        COMMIT_TIMESTAMP_CACHE_EXPIRY_HOURS, and normalizes retained entries to the
        preferred list format.

        Returns:
            dict[str, list]: Mapping of cache key to `[timestamp_iso, cached_at_iso]`
                for entries still within the expiry window.
        """
        cache_file = os.path.join(self.cache_dir, "commit_timestamps.json")
        cache_data = self.read_json(cache_file)
        if not isinstance(cache_data, dict):
            return {}

        pruned = self.prune_cache_data(
            cache_data, expiry_seconds=COMMIT_TIMESTAMP_CACHE_EXPIRY_HOURS * 3600
        )

        # Normalize to list format for consistency
        normalized = {}
        for key, value in pruned.items():
            if isinstance(value, dict):
                # Legacy format: {"timestamp": "...", "cached_at": "..."}
                timestamp = value.get("timestamp")
                cached_at = value.get("cached_at")
                if timestamp and cached_at:
                    normalized[key] = [timestamp, cached_at]
            else:
                # New format: [timestamp_iso, cached_at_iso]
                normalized[key] = list(value)

        return normalized

    def get_commit_timestamp(
        self,
        owner: str,
        repo: str,
        commit_hash: str,
        *,
        github_token: Optional[str] = None,
        allow_env_token: bool = True,
        force_refresh: bool = False,
    ) -> Optional[datetime]:
        """
        Retrieve the committer timestamp for a GitHub commit, using the on-disk cache when possible.

        Looks up a cached timestamp in commit_timestamps.json and returns it if present and not expired; otherwise fetches the commit from the GitHub API, caches the ISO timestamp together with the fetch time, and returns the parsed UTC datetime. Cache entries honor COMMIT_TIMESTAMP_CACHE_EXPIRY_HOURS; set `force_refresh` to bypass the cache.

        Parameters:
            owner (str): Repository owner (GitHub user or organization).
            repo (str): Repository name.
            commit_hash (str): Full or short commit SHA to query.
            github_token (Optional[str]): Personal access token to use for the GitHub API request; if omitted and `allow_env_token` is True, an environment token may be used.
            allow_env_token (bool): If True, allow using a token from environment-based configuration when `github_token` is not provided.
            force_refresh (bool): If True, ignore any valid cached entry and fetch from the GitHub API.

        Returns:
            Optional[datetime]: The commit committer datetime in UTC if available and parseable, `None` otherwise.
        """
        cache_key = f"{owner}/{repo}/{commit_hash}"
        cache_file = os.path.join(self.cache_dir, "commit_timestamps.json")
        cache = self.read_json(cache_file)
        if not isinstance(cache, dict):
            cache = {}

        now = datetime.now(timezone.utc)

        if not force_refresh and cache_key in cache:
            entry = cache[cache_key]
            entry_valid = (
                isinstance(entry, (list, tuple))
                and len(entry) == 2
                and isinstance(entry[0], str)
                and isinstance(entry[1], str)
            )
            if entry_valid:
                timestamp_str, cached_at_str = entry
                cached_at = parse_iso_datetime_utc(cached_at_str)
                timestamp = parse_iso_datetime_utc(timestamp_str)
                if cached_at is not None and timestamp is not None:
                    age = now - cached_at
                    if (
                        age.total_seconds()
                        < COMMIT_TIMESTAMP_CACHE_EXPIRY_HOURS * 60 * 60
                    ):
                        track_api_cache_hit()
                        logger.debug(
                            "Using cached commit timestamp for %s (cached %.0fs ago)",
                            commit_hash,
                            age.total_seconds(),
                        )
                        return timestamp
                else:
                    entry_valid = False
            if not entry_valid:
                logger.debug(
                    "Ignoring invalid commit timestamp cache entry for %s", cache_key
                )

        track_api_cache_miss()
        url = f"{GITHUB_API_BASE}/{owner}/{repo}/commits/{commit_hash}"
        try:
            response = make_github_api_request(
                url,
                github_token=github_token,
                allow_env_token=allow_env_token,
                timeout=GITHUB_API_TIMEOUT,
            )
            commit_data = response.json()
            timestamp_str = (
                commit_data.get("commit", {}).get("committer", {}).get("date")
            )
            if not timestamp_str:
                return None
            timestamp = parse_iso_datetime_utc(timestamp_str)
            if timestamp is None:
                return None
            cache[cache_key] = [timestamp.isoformat(), now.isoformat()]
            self.atomic_write_json(cache_file, cache)
            return timestamp
        except (requests.RequestException, ValueError, TypeError, KeyError) as exc:
            logger.debug(
                "Could not fetch commit timestamp for %s: %s", commit_hash, exc
            )
            return None


def _load_json_cache_with_expiry(
    cache_file_path: str,
    expiry_hours: Optional[float],
    cache_entry_validator: Callable[[dict[str, Any]], bool],
    entry_processor: Callable[[dict[str, Any], datetime], Any],
    cache_name: str,
) -> dict[str, Any]:
    """
    Load and return validated, non-expired entries from a JSON cache file.

    Each top-level entry is validated with `cache_entry_validator` and converted by
    `entry_processor` using the entry and its parsed `cached_at` timestamp. Entries
    with malformed structure, missing/invalid `cached_at`, or older than
    `expiry_hours` are skipped. If the file is missing, unreadable, or not a JSON
    object, an empty dict is returned.

    Parameters:
        cache_file_path (str): Path to the JSON cache file.
        expiry_hours (Optional[float]): Maximum age in hours for entries; if `None`,
            entries do not expire.
        cache_entry_validator (Callable[[dict[str, Any]], bool]): Returns `True` for
            entries that have the expected structure and should be processed.
        entry_processor (Callable[[dict[str, Any], datetime], Any]): Converts a
            valid cache entry and its parsed `cached_at` datetime into the value
            stored in the returned mapping.
        cache_name (str): Human-readable name for the cache used in debug messages.

    Returns:
        dict[str, Any]: Mapping of cache keys to processed values for entries that
        passed validation and are not expired.
    """
    try:
        if not os.path.exists(cache_file_path):
            return {}

        with open(cache_file_path, "r", encoding="utf-8") as f:
            cache_data = json.load(f)

        if not isinstance(cache_data, dict):
            return {}

        current_time = datetime.now(timezone.utc)
        loaded: dict[str, Any] = {}

        for cache_key, cache_entry in cache_data.items():
            try:
                if not cache_entry_validator(cache_entry):
                    logger.debug(
                        "Skipping invalid %s cache entry for %s: incorrect structure",
                        cache_name,
                        cache_key,
                    )
                    continue

                cached_at = parse_iso_datetime_utc(cache_entry.get("cached_at"))
                if cached_at is None:
                    continue
                age = current_time - cached_at
                if (
                    expiry_hours is not None
                    and age.total_seconds() >= expiry_hours * 3600
                ):
                    continue

                loaded[cache_key] = entry_processor(cache_entry, cached_at)
            except (ValueError, TypeError, KeyError):
                continue

        return loaded
    except (IOError, json.JSONDecodeError, UnicodeDecodeError):
        return {}
