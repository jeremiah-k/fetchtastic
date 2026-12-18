"""Tests for the opt-in nRF52 bootloader downloader.

Covers strict manifest validation, target/pattern mapping, the manifest
digest-to-asset correspondence, bounded download with SHA-256 verification,
managed-path safety, keep-1 retention, tracking, and the manifest cache.

The HTTP boundary is mocked on ``requests.Session.request`` so the
project-wide network blocker in tests/conftest.py stays in effect. No test
touches the live manifest or release assets.
"""

import hashlib
import json
import logging
import os
from typing import Any, List, Optional

import pytest
import requests

from fetchtastic.download.bootloader import (
    BootloaderAsset,
    BootloaderDownloader,
    BootloaderManifestError,
    build_bootloader_plan,
    match_patterns_to_targets,
    resolve_uf2_digest,
    validate_bootloader_manifest,
)
from fetchtastic.download.cache import CacheManager

pytestmark = [pytest.mark.unit, pytest.mark.core_downloads]

SHA_A = "aa" * 32
SHA_B = "bb" * 32
SHA_C = "cc" * 32
SHA_D = "dd" * 32
SHA_E = "ee" * 32


def make_manifest() -> dict[str, Any]:
    """Trimmed but structurally faithful copy of the maintenance manifest."""
    return {
        "manifestVersion": 1,
        "otafixReleaseTag": "2.6.3",
        "otafixBase": (
            "https://github.com/meshtastic/nRF52_Bootloader/releases/download/2.6.3"
        ),
        "erase": {
            "nrf52": {
                "6.1.1": {
                    "fileName": "nrf_erase2.uf2",
                    "sha256": SHA_E,
                    "expectedFirstTargetAddress": 155648,
                }
            }
        },
        "otafixSupportedTargets": ["rak4631", "tracker-t1000-e", "t-echo"],
        "otafixBleDfuByTarget": {
            "rak4631": {
                "otafixBoardSlug": "wiscore_rak4631_board",
                "softDevice": "6.1.1",
                "bleModel": "WisBlock RAK4631",
                "sha256": SHA_A,
            },
            "tracker-t1000-e": {
                "otafixBoardSlug": "t1000_e",
                "softDevice": "7.3.0",
                "sha256": SHA_B,
            },
        },
        "otafixByBoardId": {
            "WisBlock-RAK4631-Board": {
                "otafixBoardSlug": "wiscore_rak4631_board",
                "sha256": SHA_C,
            },
            "nRF52840-T1000-E-v1": {
                "otafixBoardSlug": "t1000_e",
                "sha256": SHA_D,
            },
            "TRACKER L1": {
                "otafixBoardSlug": "wio_tracker_l1",
                "sha256": SHA_E,
                "targetOverrides": {
                    "seeed_wio_tracker_L1_Pro_1W": {
                        "otafixBoardSlug": "wio_tracker_l1_pro_1w",
                        "sha256": SHA_A,
                    }
                },
            },
        },
    }


def make_downloader(tmp_path, config: Optional[dict] = None) -> BootloaderDownloader:
    base_config = {"DOWNLOAD_DIR": str(tmp_path / "downloads")}
    if config:
        base_config.update(config)
    return BootloaderDownloader(
        base_config, CacheManager(cache_dir=str(tmp_path / "cache"))
    )


class _FakeResponse:
    """Minimal requests.Response stand-in for the mocked HTTP boundary."""

    def __init__(
        self,
        status_code: int = 200,
        json_data: Any = None,
        content: Optional[bytes] = None,
        headers: Optional[dict] = None,
        chunks: Optional[List[bytes]] = None,
    ) -> None:
        self.status_code = status_code
        self._json_data = json_data
        self._content = content
        self._chunks = chunks if chunks is not None else ([content] if content else [])
        self.headers = headers or {}

    def close(self) -> None:
        pass

    def json(self) -> Any:
        if self._json_data is None:
            raise ValueError("no json body")
        return self._json_data

    def raise_for_status(self) -> None:
        if 400 <= self.status_code < 600:
            raise requests.HTTPError(f"{self.status_code} simulated error")

    def iter_content(self, chunk_size: int = 8192):
        yield from self._chunks


def asset_content(tag: str) -> bytes:
    return f"bootloader-asset-for-{tag}".encode()


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------- strict manifest validation ----------


def test_validate_accepts_faithful_manifest() -> None:
    normalized = validate_bootloader_manifest(make_manifest())
    assert normalized["tag"] == "2.6.3"
    assert normalized["supported_targets"] == ["rak4631", "tracker-t1000-e", "t-echo"]
    assert normalized["ble_by_target"]["rak4631"]["slug"] == "wiscore_rak4631_board"
    assert normalized["ble_by_target"]["rak4631"]["softdevice"] == "6.1.1"
    assert normalized["by_board_id"]["TRACKER L1"]["slug"] == "wio_tracker_l1"
    assert (
        normalized["by_board_id"]["TRACKER L1"]["overrides"][
            "seeed_wio_tracker_L1_Pro_1W"
        ]["sha256"]
        == SHA_A
    )


def test_validate_rejects_non_object_and_wrong_version() -> None:
    with pytest.raises(BootloaderManifestError):
        validate_bootloader_manifest([])
    with pytest.raises(BootloaderManifestError):
        validate_bootloader_manifest({**make_manifest(), "manifestVersion": 2})


@pytest.mark.parametrize(
    "mutate",
    [
        lambda m: m.__setitem__("otafixReleaseTag", ""),
        lambda m: m.__setitem__("otafixReleaseTag", "../evil"),
        lambda m: m.__setitem__("otafixBase", "http://github.com/x"),
        lambda m: m.__setitem__(
            "otafixBase", "https://user:pass@github.com/meshtastic/x"
        ),
        lambda m: m.__setitem__(
            "otafixBase", "https://github.com/a/../../evil/download/1"
        ),
        lambda m: m.__setitem__("otafixBase", "https://github.com/x?query=1"),
        lambda m: m.__setitem__("otafixSupportedTargets", "rak4631"),
        lambda m: m.__setitem__("otafixSupportedTargets", []),
        lambda m: m.__setitem__("otafixSupportedTargets", ["ok", "bad/../target"]),
        lambda m: m.__setitem__("otafixSupportedTargets", ["rak4631", "rak4631"]),
        lambda m: m.__setitem__("otafixBleDfuByTarget", {"rak4631": {}}),
        lambda m: m["otafixBleDfuByTarget"]["rak4631"].__setitem__("sha256", "nothex"),
        lambda m: m["otafixBleDfuByTarget"]["rak4631"].__setitem__("softDevice", ""),
        lambda m: m.__setitem__("otafixByBoardId", {"B": "not-a-dict"}),
        lambda m: m["otafixByBoardId"]["TRACKER L1"].__setitem__(
            "targetOverrides", {"t": {"otafixBoardSlug": "s", "sha256": "bad"}}
        ),
        lambda m: m["erase"]["nrf52"]["6.1.1"].__setitem__("fileName", "a/b.uf2"),
        lambda m: m["erase"]["nrf52"]["6.1.1"].__setitem__("sha256", "xyz"),
        lambda m: m.__setitem__("erase", "flat"),
    ],
)
def test_validate_rejects_malformed_manifests(mutate) -> None:
    manifest = make_manifest()
    mutate(manifest)
    with pytest.raises(BootloaderManifestError):
        validate_bootloader_manifest(manifest)


def test_validate_rejects_missing_required_sections() -> None:
    manifest = make_manifest()
    del manifest["otafixBleDfuByTarget"]
    with pytest.raises(BootloaderManifestError):
        validate_bootloader_manifest(manifest)
    manifest = make_manifest()
    del manifest["otafixByBoardId"]
    with pytest.raises(BootloaderManifestError):
        validate_bootloader_manifest(manifest)


# ---------- pattern → target mapping ----------


def test_match_patterns_exact_suffix_prefix_and_wildcard() -> None:
    targets = [
        "rak4631",
        "tracker-t1000-e",
        "t-echo",
        "seeed_wio_tracker_L1",
        "seeed_wio_tracker_L1_eink",
        "seeed_solar_node",
    ]
    matched, skipped = match_patterns_to_targets(
        ["rak4631", "t1000-e-", "firmware-t-echo.zip", "seeed"], targets
    )
    assert matched == ["rak4631", "tracker-t1000-e", "t-echo"]
    # "seeed" is a family prefix spanning several targets: ambiguous, skipped.
    assert skipped and skipped[0][0] == "seeed"
    assert "ambiguous" in skipped[0][1]

    single, _ = match_patterns_to_targets(["*wio_tracker_l1"], targets)
    assert single == ["seeed_wio_tracker_L1"]

    none_matched, none_skipped = match_patterns_to_targets(["nomatch-"], targets)
    assert none_matched == []
    assert none_skipped[0][1] == "matches no manifest target"


def test_match_patterns_preserves_manifest_order() -> None:
    targets = ["rak4631", "tracker-t1000-e", "t-echo"]
    matched, _ = match_patterns_to_targets(["t-echo", "rak4631"], targets)
    assert matched == ["rak4631", "t-echo"]


# ---------- digest resolution ----------


def test_resolve_uf2_digest_requires_single_agreed_value() -> None:
    manifest = validate_bootloader_manifest(make_manifest())
    digest_value, reason = resolve_uf2_digest(
        manifest, "rak4631", "wiscore_rak4631_board"
    )
    assert digest_value == SHA_C
    assert reason == "ok"

    # Two board entries for the same slug with different digests: ambiguous.
    conflicting = validate_bootloader_manifest(make_manifest())
    conflicting["by_board_id"]["WisBlock-RAK4631-Board-v2"] = {
        "slug": "wiscore_rak4631_board",
        "sha256": SHA_D,
        "overrides": {},
    }
    digest_value, reason = resolve_uf2_digest(
        conflicting, "rak4631", "wiscore_rak4631_board"
    )
    assert digest_value is None
    assert "disagree" in reason

    digest_value, reason = resolve_uf2_digest(manifest, "t-echo", "unknown_slug")
    assert digest_value is None
    assert "no otafixByBoardId entry" in reason


def test_resolve_uf2_digest_rejects_slug_override_conflict() -> None:
    manifest = validate_bootloader_manifest(make_manifest())
    manifest["by_board_id"]["TRACKER L1"]["overrides"]["rak4631"] = {
        "slug": "some_other_slug",
        "sha256": SHA_D,
    }
    digest_value, reason = resolve_uf2_digest(
        manifest, "rak4631", "wiscore_rak4631_board"
    )
    assert digest_value is None
    assert "targetOverrides" in reason


# ---------- plan construction ----------


def test_build_bootloader_plan_maps_supported_targets() -> None:
    manifest = validate_bootloader_manifest(make_manifest())
    plan = build_bootloader_plan(manifest, ["rak4631", "t1000-e-"])
    assert plan.tag == "2.6.3"
    assert [t.target for t in plan.targets] == ["rak4631", "tracker-t1000-e"]

    rak = plan.targets[0]
    uf2, zip_asset = rak.assets
    assert uf2.name == "update-wiscore_rak4631_board_bootloader-2.6.3_nosd.uf2"
    assert uf2.sha256 == SHA_C
    assert uf2.url == (
        "https://github.com/meshtastic/nRF52_Bootloader/releases/download/2.6.3/"
        + uf2.name
    )
    assert zip_asset.name == "wiscore_rak4631_board_bootloader-2.6.3_s140_6.1.1.zip"
    assert zip_asset.sha256 == SHA_A

    t1000 = plan.targets[1]
    assert t1000.assets[0].name == "update-t1000_e_bootloader-2.6.3_nosd.uf2"
    assert t1000.assets[1].name == "t1000_e_bootloader-2.6.3_s140_7.3.0.zip"
    assert t1000.assets[1].sha256 == SHA_B


def test_build_bootloader_plan_skips_targets_without_full_digest_coverage() -> None:
    manifest = validate_bootloader_manifest(make_manifest())
    # t-echo is supported but has no BLE DFU entry and no board digest.
    plan = build_bootloader_plan(manifest, ["t-echo", "rak4631"])
    assert [t.target for t in plan.targets] == ["rak4631"]
    assert any("no BLE DFU entry" in reason for _pattern, reason in plan.skipped)

    # Removing the board digest for rak4631 leaves no trustworthy UF2 digest.
    stripped = validate_bootloader_manifest(make_manifest())
    del stripped["by_board_id"]["WisBlock-RAK4631-Board"]
    plan = build_bootloader_plan(stripped, ["rak4631"])
    assert plan.targets == ()
    assert any("UF2 digest unresolved" in reason for _pattern, reason in plan.skipped)


def test_build_bootloader_plan_without_patterns_reports_empty_selection() -> None:
    manifest = validate_bootloader_manifest(make_manifest())
    plan = build_bootloader_plan(manifest, None)
    assert plan.targets == ()
    assert plan.skipped[0][1] == "no firmware target selection"


# ---------- selection pattern resolution ----------


def test_get_selection_patterns_combines_asset_and_extract_patterns(tmp_path) -> None:
    downloader = make_downloader(
        tmp_path,
        {
            "SELECTED_FIRMWARE_ASSETS": ["rak4631"],
            "EXTRACT_PATTERNS": ["t-echo-", "rak4631"],
        },
    )
    assert downloader.get_selection_patterns() == ["rak4631", "t-echo-"]


def test_get_selection_patterns_falls_back_to_extract_patterns(tmp_path) -> None:
    downloader = make_downloader(tmp_path, {"EXTRACT_PATTERNS": ["t-echo-"]})
    assert downloader.get_selection_patterns() == ["t-echo-"]


def test_get_selection_patterns_treats_null_extract_patterns_as_absent(
    tmp_path,
) -> None:
    downloader = make_downloader(
        tmp_path,
        {
            "SELECTED_FIRMWARE_ASSETS": ["rak4631"],
            "EXTRACT_PATTERNS": None,
        },
    )
    assert downloader.get_selection_patterns() == ["rak4631"]


def test_get_selection_patterns_treats_null_selected_assets_as_absent(tmp_path) -> None:
    downloader = make_downloader(
        tmp_path,
        {
            "SELECTED_FIRMWARE_ASSETS": None,
            "EXTRACT_PATTERNS": ["t-echo-"],
        },
    )
    assert downloader.get_selection_patterns() == ["t-echo-"]


def test_get_selection_patterns_fails_closed_on_malformed_key(tmp_path) -> None:
    downloader = make_downloader(
        tmp_path, {"SELECTED_FIRMWARE_ASSETS": ["rak4631", 42]}
    )
    with pytest.raises(ValueError, match="unsupported type or mixed members"):
        downloader.get_selection_patterns()


def test_get_selection_patterns_fails_closed_on_malformed_extract_patterns(
    tmp_path,
) -> None:
    downloader = make_downloader(
        tmp_path,
        {
            "SELECTED_FIRMWARE_ASSETS": ["rak4631"],
            "EXTRACT_PATTERNS": ["t-echo", 42],
        },
    )
    with pytest.raises(ValueError, match="unsupported type or mixed members"):
        downloader.get_selection_patterns()


def test_build_bootloader_plan_maps_extraction_patterns_with_family_assets(
    tmp_path,
) -> None:
    downloader = make_downloader(
        tmp_path,
        {
            "SELECTED_FIRMWARE_ASSETS": ["firmware-nrf52840.zip"],
            "EXTRACT_PATTERNS": ["rak4631-", "t1000-e-"],
        },
    )
    manifest = validate_bootloader_manifest(make_manifest())
    plan = build_bootloader_plan(manifest, downloader.get_selection_patterns())
    assert [target.target for target in plan.targets] == [
        "rak4631",
        "tracker-t1000-e",
    ]
    assert ("firmware-nrf52840.zip", "matches no manifest target") in plan.skipped


def test_get_selection_patterns_explicit_empty_is_empty(tmp_path) -> None:
    downloader = make_downloader(tmp_path, {"SELECTED_FIRMWARE_ASSETS": []})
    assert downloader.get_selection_patterns() == []


# ---------- managed path safety ----------


def test_resolve_target_creates_tag_directory(tmp_path) -> None:
    downloader = make_downloader(tmp_path)
    path = downloader.get_bootloader_target_path("2.6.3", "update-x.uf2", create=True)
    expected = tmp_path / "downloads" / "bootloaders" / "2.6.3" / "update-x.uf2"
    assert path == str(expected)
    assert expected.parent.is_dir()


def test_resolve_target_refuses_symlink_ancestors(tmp_path) -> None:
    downloads = tmp_path / "downloads"
    downloads.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (downloads / "bootloaders").symlink_to(outside)
    downloader = make_downloader(tmp_path)
    with pytest.raises(ValueError):
        downloader.get_bootloader_target_path("2.6.3", "update-x.uf2", create=True)


@pytest.mark.parametrize(
    "tag,name",
    [
        ("../escape", "update-x.uf2"),
        ("2.6.3", "../escape.uf2"),
        ("2.6.3", "sub/dir/update-x.uf2"),
        ("", "update-x.uf2"),
        ("2.6.3", ""),
    ],
)
def test_resolve_target_refuses_unsafe_components(tmp_path, tag, name) -> None:
    downloader = make_downloader(tmp_path)
    with pytest.raises(ValueError):
        downloader.get_bootloader_target_path(tag, name, create=True)


# ---------- bounded download with digest verification ----------


def _mock_manifest_response(mocker) -> None:
    mocker.patch(
        "requests.Session.request",
        side_effect=[
            _FakeResponse(200, json_data=make_manifest()),
            _FakeResponse(200, json_data=make_manifest()),
        ],
    )


def test_download_bootloader_asset_verifies_and_installs(tmp_path, mocker) -> None:
    downloader = make_downloader(tmp_path)
    content = asset_content("2.6.3")
    asset = BootloaderAsset(
        name="update-wiscore_rak4631_board_bootloader-2.6.3_nosd.uf2",
        url="https://example.com/update.uf2",
        sha256=digest(content),
        kind="uf2",
    )
    mocker.patch(
        "requests.Session.request",
        side_effect=[
            _FakeResponse(
                200, content=content, headers={"Content-Length": str(len(content))}
            ),
            _FakeResponse(
                200, content=content, headers={"Content-Length": str(len(content))}
            ),
        ],
    )
    result = downloader.download_bootloader_asset("2.6.3", asset)
    assert result.success and not result.was_skipped
    written = tmp_path / "downloads" / "bootloaders" / "2.6.3" / asset.name
    assert written.read_bytes() == content
    assert result.file_size == len(content)
    # No partial temp files remain.
    tag_dir = written.parent
    assert not [p for p in tag_dir.iterdir() if p.name.startswith(".tmp-bootloader-")]

    # A second download of the same verified asset is a skip, not a fetch.
    result = downloader.download_bootloader_asset("2.6.3", asset)
    assert result.success and result.was_skipped


def test_download_bootloader_asset_removes_hash_mismatch(tmp_path, mocker) -> None:
    downloader = make_downloader(tmp_path)
    asset = BootloaderAsset(
        name="update-wiscore_rak4631_board_bootloader-2.6.3_nosd.uf2",
        url="https://example.com/update.uf2",
        sha256=digest(asset_content("expected")),
        kind="uf2",
    )
    mocker.patch(
        "requests.Session.request",
        side_effect=[
            _FakeResponse(200, content=b"tampered-bytes"),
            _FakeResponse(200, content=b"tampered-bytes"),
        ],
    )
    result = downloader.download_bootloader_asset("2.6.3", asset)
    assert not result.success
    assert result.is_retryable is False
    assert result.error_type == "validation_error"
    target = tmp_path / "downloads" / "bootloaders" / "2.6.3" / asset.name
    assert not target.exists()
    tag_dir = target.parent
    assert not [p for p in tag_dir.iterdir() if p.name.startswith(".tmp-bootloader-")]


def test_download_bootloader_asset_enforces_size_cap(tmp_path, mocker) -> None:
    from fetchtastic.constants import MAX_BOOTLOADER_ASSET_BYTES

    downloader = make_downloader(tmp_path)
    asset = BootloaderAsset(
        name="update-x_bootloader-2.6.3_nosd.uf2",
        url="https://example.com/update.uf2",
        sha256=digest(b"x"),
        kind="uf2",
    )
    oversized = _FakeResponse(
        200,
        content=b"x",
        headers={"Content-Length": str(MAX_BOOTLOADER_ASSET_BYTES + 1)},
    )
    mocker.patch("requests.Session.request", return_value=oversized)
    result = downloader.download_bootloader_asset("2.6.3", asset)
    assert not result.success
    assert result.is_retryable is False
    assert result.error_type == "validation_error"
    assert "size cap" in (result.error_message or "")


def test_download_bootloader_asset_enforces_streaming_cap(tmp_path, mocker) -> None:
    mocker.patch("fetchtastic.download.bootloader.MAX_BOOTLOADER_ASSET_BYTES", 4)
    downloader = make_downloader(tmp_path)
    asset = BootloaderAsset(
        name="update-x_bootloader-2.6.3_nosd.uf2",
        url="https://example.com/update.uf2",
        sha256=digest(b"12345"),
        kind="uf2",
    )
    streaming = _FakeResponse(200, chunks=[b"1234", b"5"])
    mocker.patch("requests.Session.request", return_value=streaming)
    result = downloader.download_bootloader_asset("2.6.3", asset)
    assert not result.success
    assert "size cap" in (result.error_message or "")


def test_download_bootloader_asset_network_failure_is_retryable(
    tmp_path, mocker
) -> None:
    downloader = make_downloader(tmp_path)
    asset = BootloaderAsset(
        name="update-x_bootloader-2.6.3_nosd.uf2",
        url="https://example.com/update.uf2",
        sha256=digest(b"x"),
        kind="uf2",
    )
    mocker.patch(
        "requests.Session.request",
        side_effect=requests.ConnectionError("boom"),
    )
    result = downloader.download_bootloader_asset("2.6.3", asset)
    assert not result.success
    assert result.is_retryable is True
    assert result.error_type == "network_error"
    tag_dir = tmp_path / "downloads" / "bootloaders" / "2.6.3"
    if tag_dir.exists():
        assert not [
            p for p in tag_dir.iterdir() if p.name.startswith(".tmp-bootloader-")
        ]


def test_download_bootloader_asset_refuses_symlink_target(tmp_path, mocker) -> None:
    downloader = make_downloader(tmp_path)
    asset = BootloaderAsset(
        name="update-x_bootloader-2.6.3_nosd.uf2",
        url="https://example.com/update.uf2",
        sha256=digest(b"x"),
        kind="uf2",
    )
    tag_dir = tmp_path / "downloads" / "bootloaders" / "2.6.3"
    tag_dir.mkdir(parents=True)
    (tag_dir / asset.name).symlink_to(tmp_path / "outside-target")
    request_calls: list[Any] = []

    def record(*args: Any, **kwargs: Any) -> _FakeResponse:
        request_calls.append(args)
        return _FakeResponse(200, content=b"x")

    mocker.patch("requests.Session.request", side_effect=record)
    result = downloader.download_bootloader_asset("2.6.3", asset)
    assert not result.success
    assert "symlink" in (result.error_message or "")
    # The link was removed; no download was issued for this refused asset.
    assert not request_calls
    assert not (tag_dir / asset.name).is_symlink()


# ---------- retry path ----------


def test_retry_bootloader_asset_verifies_against_recorded_digest(
    tmp_path, mocker
) -> None:
    downloader = make_downloader(tmp_path)
    content = asset_content("2.6.3")
    asset = BootloaderAsset(
        name="update-x_bootloader-2.6.3_nosd.uf2",
        url="https://example.com/update.uf2",
        sha256=digest(content),
        kind="uf2",
    )
    target = tmp_path / "downloads" / "bootloaders" / "2.6.3" / asset.name
    failed = downloader.create_download_result(
        success=False,
        release_tag="2.6.3",
        file_path=str(target),
        download_url=asset.url,
        file_type="bootloader",
        is_retryable=True,
        error_type="network_error",
        error_details={"sha256": asset.sha256},
    )
    failed.retry_count = 1
    mocker.patch(
        "requests.Session.request",
        side_effect=[
            _FakeResponse(200, content=content),
            _FakeResponse(200, content=content),
        ],
    )
    retried = downloader.retry_bootloader_asset(failed)
    assert retried.success
    assert retried.retry_count == failed.retry_count + 1
    assert target.read_bytes() == content


def test_retry_bootloader_asset_skips_without_trusted_digest(tmp_path) -> None:
    downloader = make_downloader(tmp_path)
    failed = downloader.create_download_result(
        success=False,
        release_tag="2.6.3",
        file_path="/tmp/whatever.uf2",
        download_url="https://example.com/x",
        file_type="bootloader",
        error_type="network_error",
        error_details=None,
    )
    failed.retry_count = 1
    retried = downloader.retry_bootloader_asset(failed)
    assert not retried.success
    assert retried.is_retryable is False
    assert "digest" in (retried.error_message or "")


# ---------- tracking, retention, latest pointer ----------


def test_tracking_roundtrip_and_should_process(tmp_path, mocker) -> None:
    downloader = make_downloader(tmp_path, {"SELECTED_FIRMWARE_ASSETS": ["rak4631"]})
    manifest = make_manifest()
    uf2_bytes = asset_content("uf2")
    zip_bytes = asset_content("zip")
    manifest["otafixByBoardId"]["WisBlock-RAK4631-Board"]["sha256"] = digest(uf2_bytes)
    manifest["otafixBleDfuByTarget"]["rak4631"]["sha256"] = digest(zip_bytes)
    plan = build_bootloader_plan(validate_bootloader_manifest(manifest), ["rak4631"])
    contents = {
        asset.url: body
        for target_plan in plan.targets
        for asset, body in zip(target_plan.assets, (uf2_bytes, zip_bytes), strict=True)
    }

    def fake_request(method: str, url: str, **_kwargs: Any) -> _FakeResponse:
        return _FakeResponse(
            200,
            content=contents[url],
            headers={"Content-Length": str(len(contents[url]))},
        )

    mocker.patch("requests.Session.request", side_effect=fake_request)
    assert downloader.should_process_bootloaders(plan) is True
    for target_plan in plan.targets:
        for asset in target_plan.assets:
            result = downloader.download_bootloader_asset(plan.tag, asset)
            assert result.success
    assert downloader.update_bootloader_tracking(plan.tag) is True
    assert downloader.get_bootloader_tracking_tag() == "2.6.3"
    # With the tag tracked and every asset verified on disk, no processing.
    assert downloader.should_process_bootloaders(plan) is False

    # Corrupting one tracked asset flips the decision back to "process".
    tag_dir = tmp_path / "downloads" / "bootloaders" / "2.6.3"
    first_asset = plan.targets[0].assets[0]
    (tag_dir / first_asset.name).write_bytes(b"corrupted")
    assert downloader.should_process_bootloaders(plan) is True


def test_cleanup_superseded_bootloaders_keeps_only_current(tmp_path) -> None:
    downloader = make_downloader(tmp_path)
    root = tmp_path / "downloads" / "bootloaders"
    (root / "2.6.3").mkdir(parents=True)
    (root / "2.5.0").mkdir()
    (root / "not-a-tag").mkdir()
    (root / "latest").symlink_to(root / "2.5.0")
    name = "update-x_bootloader-2.5.0_nosd.uf2"
    (root / "2.5.0" / name).write_bytes(b"old")
    (root / "2.5.0" / ".fetchtastic-bootloader.json").write_text(
        json.dumps({"tag": "2.5.0", "assets": {name: digest(b"old")}})
    )
    (root / "backup-2026").mkdir()
    (root / "backup-2026" / "notes.txt").write_text("keep")

    removed = downloader.cleanup_superseded_bootloaders("2.6.3")
    assert removed == 1
    assert (root / "2.6.3").is_dir()
    assert (root / "not-a-tag").is_dir()
    assert (root / "backup-2026" / "notes.txt").read_text() == "keep"
    assert not (root / "2.5.0").exists()
    # The stale latest pointer is removed along with its target.
    assert not (root / "latest").is_symlink()


def _make_managed_release(root, tag: str) -> None:
    """Create a verified managed bootloader release directory for ``tag``."""
    tag_dir = root / tag
    tag_dir.mkdir(parents=True, exist_ok=True)
    name = f"update-x_bootloader-{tag}_nosd.uf2"
    (tag_dir / name).write_bytes(b"payload")
    (tag_dir / ".fetchtastic-bootloader.json").write_text(
        json.dumps({"tag": tag, "assets": {name: digest(b"payload")}})
    )


def test_cleanup_retention_keeps_newest_within_window(tmp_path) -> None:
    downloader = make_downloader(tmp_path, {"BOOTLOADER_VERSIONS_TO_KEEP": 2})
    root = tmp_path / "downloads" / "bootloaders"
    for tag in ("2.4.0", "2.5.0", "2.6.0", "2.6.3"):
        _make_managed_release(root, tag)
    assert downloader.cleanup_superseded_bootloaders("2.6.3") == 2
    assert (root / "2.6.3").is_dir()
    assert (root / "2.6.0").is_dir()
    assert not (root / "2.5.0").exists()
    assert not (root / "2.4.0").exists()


def test_cleanup_retention_window_of_three(tmp_path) -> None:
    downloader = make_downloader(tmp_path, {"BOOTLOADER_VERSIONS_TO_KEEP": 3})
    root = tmp_path / "downloads" / "bootloaders"
    for tag in ("2.4.0", "2.5.0", "2.6.0", "2.6.3"):
        _make_managed_release(root, tag)
    assert downloader.cleanup_superseded_bootloaders("2.6.3") == 1
    for tag in ("2.6.3", "2.6.0", "2.5.0"):
        assert (root / tag).is_dir()
    assert not (root / "2.4.0").exists()


def test_cleanup_retention_always_keeps_current_tag(tmp_path) -> None:
    # Downgrade: the tracked current release is older than every other
    # managed release and still survives the retention window.
    downloader = make_downloader(tmp_path, {"BOOTLOADER_VERSIONS_TO_KEEP": 2})
    root = tmp_path / "downloads" / "bootloaders"
    for tag in ("2.4.0", "2.6.0", "2.6.3"):
        _make_managed_release(root, tag)
    assert downloader.cleanup_superseded_bootloaders("2.4.0") == 1
    assert (root / "2.4.0").is_dir()
    assert (root / "2.6.3").is_dir()
    assert not (root / "2.6.0").exists()


@pytest.mark.parametrize("raw", [0, -3, "abc", None])
def test_cleanup_retention_invalid_value_falls_back_to_keep_one(tmp_path, raw) -> None:
    downloader = make_downloader(tmp_path, {"BOOTLOADER_VERSIONS_TO_KEEP": raw})
    root = tmp_path / "downloads" / "bootloaders"
    for tag in ("2.5.0", "2.6.0", "2.6.3"):
        _make_managed_release(root, tag)
    assert downloader.cleanup_superseded_bootloaders("2.6.3") == 2
    assert (root / "2.6.3").is_dir()
    assert not (root / "2.5.0").exists()
    assert not (root / "2.6.0").exists()


def test_cleanup_retention_removes_unrankable_managed_tag_first(tmp_path) -> None:
    # A managed tag that does not parse as a version sorts below every
    # versioned tag: keep-1 still removes it, keep-2 keeps it when the
    # window has room after the versioned releases.
    root = tmp_path / "downloads" / "bootloaders"
    _make_managed_release(root, "legacy-2026-01")
    _make_managed_release(root, "2.6.3")
    downloader = make_downloader(tmp_path)
    assert downloader.cleanup_superseded_bootloaders("2.6.3") == 1
    assert not (root / "legacy-2026-01").exists()

    _make_managed_release(root, "legacy-2026-01")
    downloader = make_downloader(tmp_path, {"BOOTLOADER_VERSIONS_TO_KEEP": 2})
    assert downloader.cleanup_superseded_bootloaders("2.6.3") == 0
    assert (root / "legacy-2026-01").is_dir()


@pytest.mark.parametrize("raw", [2.9, True, "3", [2]])
def test_cleanup_retention_non_integer_value_warns_and_falls_back_to_keep_one(
    tmp_path, raw, caplog
) -> None:
    # Floats would truncate silently and booleans would read as 1, so every
    # non-integer type warns and falls back to the default instead.
    downloader = make_downloader(tmp_path, {"BOOTLOADER_VERSIONS_TO_KEEP": raw})
    root = tmp_path / "downloads" / "bootloaders"
    for tag in ("2.5.0", "2.6.0", "2.6.3"):
        _make_managed_release(root, tag)
    with caplog.at_level(logging.WARNING):
        assert downloader.cleanup_superseded_bootloaders("2.6.3") == 2
    assert (root / "2.6.3").is_dir()
    assert not (root / "2.5.0").exists()
    assert not (root / "2.6.0").exists()
    assert any(
        "Invalid BOOTLOADER_VERSIONS_TO_KEEP" in record.getMessage()
        for record in caplog.records
    )


def test_cleanup_retention_breaks_equal_version_tie_by_tag_name(tmp_path) -> None:
    # PEP 440 parses "2.6" and "2.6.0" as the same version; the tag name
    # breaks the tie deterministically so the window never depends on
    # directory scan order.
    root = tmp_path / "downloads" / "bootloaders"
    _make_managed_release(root, "2.6")
    _make_managed_release(root, "2.6.0")
    _make_managed_release(root, "2.4.0")
    downloader = make_downloader(tmp_path, {"BOOTLOADER_VERSIONS_TO_KEEP": 2})
    assert downloader.cleanup_superseded_bootloaders("2.4.0") == 1
    assert (root / "2.6.0").is_dir()
    assert not (root / "2.6").exists()
    assert (root / "2.4.0").is_dir()


def test_cleanup_retention_leaves_release_modified_after_scan(tmp_path, mocker) -> None:
    # The removal pass re-verifies the recorded digests immediately before
    # unlinking, so a release modified after the scan is left alone.
    root = tmp_path / "downloads" / "bootloaders"
    _make_managed_release(root, "2.4.0")
    _make_managed_release(root, "2.5.0")
    _make_managed_release(root, "2.6.3")
    downloader = make_downloader(tmp_path)
    real = BootloaderDownloader._managed_assets

    def scan_then_tamper(path, tag):
        result = real(path, tag)
        if tag == "2.5.0":
            for asset in root.joinpath("2.5.0").iterdir():
                if asset.name != ".fetchtastic-bootloader.json":
                    asset.write_bytes(asset.read_bytes() + b"tampered")
        return result

    mocker.patch.object(
        BootloaderDownloader, "_managed_assets", side_effect=scan_then_tamper
    )
    assert downloader.cleanup_superseded_bootloaders("2.4.0") == 1
    assert (root / "2.4.0").is_dir()
    assert (root / "2.5.0").is_dir()
    assert not (root / "2.6.3").exists()
    assert (
        root / "2.5.0" / "update-x_bootloader-2.5.0_nosd.uf2"
    ).read_bytes().endswith(b"tampered")


def test_cleanup_retention_latest_pointer_tracks_window(tmp_path) -> None:
    downloader = make_downloader(tmp_path, {"BOOTLOADER_VERSIONS_TO_KEEP": 2})
    root = tmp_path / "downloads" / "bootloaders"
    for tag in ("2.5.0", "2.6.0", "2.6.3"):
        _make_managed_release(root, tag)
    (root / "latest").symlink_to("2.5.0")
    assert downloader.cleanup_superseded_bootloaders("2.6.3") == 1
    assert not (root / "2.5.0").exists()
    # The pointer followed its release out.
    assert not (root / "latest").is_symlink()

    (root / "latest").symlink_to("2.6.0")
    assert downloader.cleanup_superseded_bootloaders("2.6.3") == 0
    assert os.readlink(root / "latest") == "2.6.0"


def test_explicit_clean_ignores_retention_window(tmp_path) -> None:
    downloader = make_downloader(tmp_path, {"BOOTLOADER_VERSIONS_TO_KEEP": 3})
    root = tmp_path / "bootloaders"
    for tag in ("2.4.0", "2.5.0", "2.6.3"):
        _make_managed_release(root, tag)
    assert BootloaderDownloader.cleanup_managed_releases(str(tmp_path)) == 3
    for tag in ("2.4.0", "2.5.0", "2.6.3"):
        assert not (root / tag).exists()


def test_cleanup_aborts_on_symlinked_root(tmp_path) -> None:
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (downloads / "bootloaders").symlink_to(outside)
    downloader = make_downloader(tmp_path)
    assert downloader.cleanup_superseded_bootloaders("2.6.3") == 0


def test_latest_pointer_update(tmp_path) -> None:
    downloader = make_downloader(tmp_path)
    root = tmp_path / "downloads" / "bootloaders"
    (root / "2.6.3").mkdir(parents=True)
    assert downloader.update_latest_pointer_for_bootloaders("2.6.3") is True
    assert (root / "latest").is_symlink()
    assert os.readlink(root / "latest") == "2.6.3"


# ---------- manifest cache ----------


def test_get_bootloader_manifest_caches_with_ttl(tmp_path, mocker) -> None:
    cache_manager = CacheManager(cache_dir=str(tmp_path / "cache"))
    response = _FakeResponse(200, json_data=make_manifest())
    mock = mocker.patch("requests.Session.request", return_value=response)
    first = cache_manager.get_bootloader_manifest(force_refresh=True)
    assert first["otafixReleaseTag"] == "2.6.3"
    # Within TTL: served from cache, no new HTTP call.
    second = cache_manager.get_bootloader_manifest()
    assert second == first
    assert mock.call_count == 1


def test_get_bootloader_manifest_force_refresh_bypasses_cache(tmp_path, mocker) -> None:
    cache_manager = CacheManager(cache_dir=str(tmp_path / "cache"))
    responses = iter(
        [
            _FakeResponse(200, json_data=make_manifest()),
            _FakeResponse(
                200, json_data={**make_manifest(), "otafixReleaseTag": "2.7.0"}
            ),
        ]
    )
    mocker.patch(
        "requests.Session.request", side_effect=lambda *a, **k: next(responses)
    )
    first = cache_manager.get_bootloader_manifest(force_refresh=True)
    second = cache_manager.get_bootloader_manifest(force_refresh=True)
    assert first["otafixReleaseTag"] == "2.6.3"
    assert second["otafixReleaseTag"] == "2.7.0"


def test_get_bootloader_manifest_propagates_transport_errors(tmp_path, mocker) -> None:
    cache_manager = CacheManager(cache_dir=str(tmp_path / "cache"))
    mocker.patch(
        "requests.Session.request",
        side_effect=requests.ConnectionError("down"),
    )
    with pytest.raises(requests.ConnectionError):
        cache_manager.get_bootloader_manifest(force_refresh=True)
    # The [] sentinel must not be persisted as a valid payload.
    cache_file = cache_manager.get_cache_file_path("bootloader_manifest")
    if os.path.exists(cache_file):
        with open(cache_file, "r", encoding="utf-8") as handle:
            cached = json.load(handle)
        assert cached.get("manifest") is None


def test_get_bootloader_manifest_rejects_non_dict_payload(tmp_path, mocker) -> None:
    cache_manager = CacheManager(cache_dir=str(tmp_path / "cache"))
    mocker.patch(
        "requests.Session.request",
        return_value=_FakeResponse(200, json_data=["not", "a", "dict"]),
    )
    with pytest.raises(ValueError):
        cache_manager.get_bootloader_manifest(force_refresh=True)


@pytest.mark.parametrize(
    "pattern",
    ["firmware-seeed_wio_tracker_L1.zip", "firmware-seeed_wio_tracker_L1-ota.zip"],
)
def test_exact_target_wins_over_family_variants(pattern):
    targets = ["seeed_wio_tracker_L1", "seeed_wio_tracker_L1_eink"]
    assert match_patterns_to_targets([pattern], targets) == ([targets[0]], [])
    assert match_patterns_to_targets(["seeed_wio_tracker_L1_"], targets) == (
        [targets[1]],
        [],
    )


def test_conflicting_alias_digests_fail_before_download():
    raw = make_manifest()
    raw["otafixSupportedTargets"].append("alias")
    raw["otafixBleDfuByTarget"]["alias"] = dict(
        raw["otafixBleDfuByTarget"]["rak4631"], sha256=SHA_B
    )
    with pytest.raises(BootloaderManifestError, match="conflicting digests"):
        build_bootloader_plan(validate_bootloader_manifest(raw), ["rak4631", "alias"])
    raw["otafixBleDfuByTarget"]["alias"]["sha256"] = SHA_A
    assert (
        len(
            build_bootloader_plan(
                validate_bootloader_manifest(raw), ["rak4631", "alias"]
            ).targets
        )
        == 2
    )


def test_missing_digest_does_not_poison_unrelated_target():
    raw = make_manifest()
    del raw["otafixByBoardId"]["WisBlock-RAK4631-Board"]["sha256"]
    plan = build_bootloader_plan(
        validate_bootloader_manifest(raw), ["rak4631", "tracker-t1000-e"]
    )
    assert [t.target for t in plan.targets] == ["tracker-t1000-e"]
    assert "missing UF2 digest" in plan.skipped[0][1]


def test_cache_rejects_invalid_fresh_manifest_and_preserves_previous(tmp_path, mocker):
    manager = CacheManager(cache_dir=str(tmp_path / "cache"))
    mocker.patch(
        "requests.Session.request",
        side_effect=[
            _FakeResponse(200, json_data=make_manifest()),
            _FakeResponse(200, json_data={"invalid": True}),
        ],
    )
    good = manager.get_bootloader_manifest(force_refresh=True)
    with pytest.raises(BootloaderManifestError):
        manager.get_bootloader_manifest(force_refresh=True)
    assert manager.get_bootloader_manifest() == good


def test_cache_clear_preserves_verified_tracking(tmp_path):
    downloader = make_downloader(tmp_path)
    assert downloader.update_bootloader_tracking("2.6.3")
    assert downloader.cache_manager.clear_all_caches()
    assert downloader.get_bootloader_tracking_tag() == "2.6.3"


def test_directory_collision_is_nonretryable(tmp_path):
    downloader = make_downloader(tmp_path)
    root = tmp_path / "downloads" / "bootloaders"
    root.mkdir(parents=True)
    (root / "2.6.3").write_text("not a directory")
    asset = BootloaderAsset(
        "update-x_bootloader-2.6.3_nosd.uf2", "https://example.com/x", SHA_A, "uf2"
    )
    result = downloader.download_bootloader_asset("2.6.3", asset)
    assert (
        not result.success
        and not result.is_retryable
        and result.error_type == "filesystem_error"
    )


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFO")
def test_fifo_refused_without_hashing(tmp_path):
    downloader = make_downloader(tmp_path)
    asset = BootloaderAsset(
        "update-x_bootloader-2.6.3_nosd.uf2", "https://example.com/x", SHA_A, "uf2"
    )
    path = downloader.get_bootloader_target_path("2.6.3", asset.name, create=True)
    os.mkfifo(path)
    result = downloader.download_bootloader_asset("2.6.3", asset)
    assert not result.success and not result.is_retryable


def test_redirects_never_read_body_and_close_before_following(tmp_path, mocker):
    downloader = make_downloader(tmp_path)
    body = b"asset"
    asset = BootloaderAsset(
        "update-x_bootloader-2.6.3_nosd.uf2",
        "https://example.com/x",
        digest(body),
        "uf2",
    )
    redirect = _FakeResponse(302, headers={"Location": "https://cdn.example.com/x"})
    redirect.iter_content = mocker.Mock(
        side_effect=AssertionError("redirect body read")
    )
    redirect.close = mocker.Mock()
    final = _FakeResponse(200, content=body)
    final.close = mocker.Mock()

    def request(method, url, **kwargs):
        assert kwargs["allow_redirects"] is False
        if url == asset.url:
            return redirect
        redirect.close.assert_called_once()
        return final

    mocker.patch("requests.Session.request", side_effect=request)
    assert downloader.download_bootloader_asset("2.6.3", asset).success
    final.close.assert_called_once()


@pytest.mark.parametrize("extra", [True, False])
def test_cleanup_preserves_unrecognized_or_modified_release(tmp_path, extra):
    downloader = make_downloader(tmp_path)
    root = tmp_path / "downloads" / "bootloaders" / "2.5.0"
    root.mkdir(parents=True)
    name = "update-x_bootloader-2.5.0_nosd.uf2"
    (root / name).write_bytes(b"old" if extra else b"modified")
    (root / ".fetchtastic-bootloader.json").write_text(
        json.dumps({"tag": "2.5.0", "assets": {name: digest(b"old")}})
    )
    if extra:
        (root / "notes.txt").write_text("keep")
    assert downloader.cleanup_superseded_bootloaders("2.6.3") == 0
    assert (root / name).exists()
    if extra:
        assert (root / "notes.txt").read_text() == "keep"


@pytest.mark.parametrize("zip_digest", [SHA_A, SHA_B])
def test_case_insensitive_asset_aliases_are_rejected(zip_digest):
    raw = make_manifest()
    slug = "WISCORE_RAK4631_BOARD"
    raw["otafixSupportedTargets"].append("case-alias")
    raw["otafixBleDfuByTarget"]["case-alias"] = dict(
        raw["otafixBleDfuByTarget"]["rak4631"],
        otafixBoardSlug=slug,
        sha256=zip_digest,
    )
    raw["otafixByBoardId"]["Case Alias"] = {
        "otafixBoardSlug": slug,
        "sha256": SHA_C,
    }
    with pytest.raises(BootloaderManifestError, match="case-insensitive.*collision"):
        build_bootloader_plan(
            validate_bootloader_manifest(raw), ["rak4631", "case-alias"]
        )


def test_explicit_clean_removes_only_verified_bootloader_releases(tmp_path):
    root = tmp_path / "bootloaders"
    owned = root / "2.5.0"
    owned.mkdir(parents=True)
    name = "update-x_bootloader-2.5.0_nosd.uf2"
    (owned / name).write_bytes(b"old")
    (owned / ".fetchtastic-bootloader.json").write_text(
        json.dumps({"tag": "2.5.0", "assets": {name: digest(b"old")}})
    )
    (root / "latest").symlink_to("2.5.0")
    (root / "notes.txt").write_text("keep")
    (root / "2.6.0").mkdir()
    (root / "2.6.0" / "backup.uf2").write_bytes(b"keep")
    assert BootloaderDownloader.cleanup_managed_releases(str(tmp_path)) == 1
    assert not owned.exists()
    assert not (root / "latest").is_symlink()
    assert (root / "notes.txt").read_text() == "keep"
    assert (root / "2.6.0" / "backup.uf2").read_bytes() == b"keep"


def test_explicit_clean_does_not_claim_unrecognized_latest_pointer(tmp_path):
    root = tmp_path / "bootloaders"
    root.mkdir()
    (root / "latest").symlink_to("2026.1")
    assert BootloaderDownloader.cleanup_managed_releases(str(tmp_path)) == 0
    assert os.readlink(root / "latest") == "2026.1"


def test_automatic_cleanup_preserves_unowned_latest_pointer(tmp_path):
    downloader = make_downloader(tmp_path)
    root = tmp_path / "downloads" / "bootloaders"
    user_dir = root / "user-build"
    user_dir.mkdir(parents=True)
    (root / "latest").symlink_to("user-build")
    assert downloader.cleanup_superseded_bootloaders("2.6.3") == 0
    assert os.readlink(root / "latest") == "user-build"
