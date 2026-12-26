"""Semantic stable client-app asset selection and fallback tests."""

import logging
from pathlib import Path

import pytest

from fetchtastic.constants import APP_DIR_NAME
from fetchtastic.download.cache import CacheManager
from fetchtastic.download.client_app import MeshtasticClientAppDownloader
from fetchtastic.download.desktop import MeshtasticDesktopDownloader
from fetchtastic.download.interfaces import Asset, Release

pytestmark = [pytest.mark.unit, pytest.mark.core_downloads]


@pytest.fixture
def make_downloader(tmp_path):
    def _factory(patterns, excludes=None, cls=MeshtasticClientAppDownloader):
        config = {
            "DOWNLOAD_DIR": str(tmp_path / "downloads"),
            "SAVE_CLIENT_APPS": True,
            "SELECTED_APP_ASSETS": list(patterns),
            "CHECK_APP_SNAPSHOTS": False,
            "EXCLUDE_PATTERNS": list(excludes or []),
        }
        cache = CacheManager(cache_dir=str(tmp_path / "cache"))
        return cls(config, cache)

    return _factory


def _make_release(*names: str) -> Release:
    return Release(
        tag_name="v2.8.6",
        prerelease=False,
        assets=[
            Asset(
                name=name,
                download_url=f"https://example.invalid/{name}",
                size=4,
            )
            for name in names
        ],
    )


_SNAPSHOT_VARIANTS = [
    ("fdroid", "arm64-v8a"),
    ("fdroid", "armeabi-v7a"),
    ("fdroid", "universal"),
    ("foss", "arm64-v8a"),
    ("foss", "armeabi-v7a"),
    ("foss", "universal"),
    ("google", "arm64-v8a"),
    ("google", "universal"),
]


def _make_snapshot_release(version_code: int = 100) -> Release:
    return Release(
        tag_name="snapshot",
        prerelease=True,
        assets=[
            Asset(
                name=f"androidApp-{flavor}-{abi}-debug-{version_code}.apk",
                download_url=(
                    f"https://example.invalid/androidApp-{flavor}-{abi}-"
                    f"debug-{version_code}.apk"
                ),
                size=4,
            )
            for flavor, abi in _SNAPSHOT_VARIANTS
        ],
    )


def test_stable_android_universal_assets_match_semantically(make_downloader):
    """Stable app/androidApp names share semantic identity across prefixes."""
    dl = make_downloader(["androidApp-foss-universal-release.apk"])
    assert dl.should_download_asset("app-foss-universal-release.apk") is True
    assert dl.should_download_asset("androidApp-foss-universal-release.apk") is True
    assert dl.should_download_asset("androidApp-fdroid-universal-release.apk") is True
    assert dl.should_download_asset("app-foss-arm64-v8a-release.apk") is False
    assert dl.should_download_asset("app-google-universal-release.apk") is False

    dl = make_downloader(["androidApp-fdroid-universal-release.apk"])
    assert dl.should_download_asset("app-foss-universal-release.apk") is True
    assert dl.should_download_asset("androidApp-fdroid-universal-release.apk") is True
    assert dl.should_download_asset("app-google-universal-release.apk") is False


@pytest.mark.parametrize(
    "pattern",
    [
        "app-fdroid-universal-release.apk",
        "app-foss-universal-release.apk",
        "androidApp-foss-universal-release.apk",
        "*fdroid*universal*.apk",
    ],
)
def test_stable_fdroid_universal_pattern_rejects_arm64(make_downloader, pattern):
    """A universal-specific fdroid/foss pattern must not broaden to other ABIs."""
    dl = make_downloader([pattern])
    assert dl.should_download_asset("app-foss-universal-release.apk") is True
    assert dl.should_download_asset("androidApp-foss-universal-release.apk") is True
    assert dl.should_download_asset("app-foss-arm64-v8a-release.apk") is False
    assert dl.should_download_asset("androidApp-foss-arm64-v8a-release.apk") is False
    assert dl.should_download_asset("app-google-universal-release.apk") is False


@pytest.mark.parametrize(
    "pattern,asset_name,expected",
    [
        ("*fdroid*.apk", "app-foss-arm64-v8a-release.apk", True),
        ("*fdroid*.apk", "ANDROIDAPP-FDROID-UNIVERSAL-RELEASE.APK", True),
        ("*fdroid*.apk", "app-google-universal-release.apk", False),
        ("*fdroid*.apk", "Meshtastic-2.8.6.dmg", False),
        ("*foss*.apk", "app-fdroid-universal-release.apk", True),
        ("*foss*.apk", "androidApp-foss-armeabi-v7a-release.apk", True),
        ("*foss*.apk", "app-google-universal-release.apk", False),
        ("*google*.apk", "app-google-arm64-v8a-release.apk", True),
        ("*google*.apk", "meshtastic.apk", True),
        ("*google*.apk", "app-foss-universal-release.apk", False),
        ("*universal*.apk", "app-foss-universal-release.apk", True),
        ("*universal*.apk", "app-foss-arm64-v8a-release.apk", False),
        ("androidApp-*.apk", "androidApp-foss-universal-release.apk", True),
        ("androidApp-*.apk", "app-foss-universal-release.apk", False),
        ("*.apk", "androidApp-foss-universal-release.apk", True),
        ("*.apk", "meshtastic.apk", True),
        ("*.apk", "Meshtastic-2.8.6.dmg", False),
        ("*.apk", "readme.txt", False),
    ],
)
def test_stable_wildcard_apk_patterns_match_semantically(
    make_downloader, pattern, asset_name, expected
):
    dl = make_downloader([pattern])
    assert dl.should_download_asset(asset_name) is expected


@pytest.mark.parametrize(
    "pattern,asset_name,expected",
    [
        (
            "app-fdroid-[u]niversal-release.apk",
            "app-foss-universal-release.apk",
            True,
        ),
        (
            "app-fdroid-[u]niversal-release.apk",
            "app-foss-arm64-v8a-release.apk",
            False,
        ),
        (
            "androidApp-fdroid-[a]rm64-v8a-release.apk",
            "app-foss-arm64-v8a-release.apk",
            True,
        ),
        (
            "androidApp-fdroid-[a]rm64-v8a-release.apk",
            "app-foss-universal-release.apk",
            False,
        ),
        (
            "androidApp-fdroid-[u]niversal-release.apk",
            "androidApp-foss-universal-release.apk",
            True,
        ),
        (
            "app-foss-[a]rmeabi-v7a-release.apk",
            "app-fdroid-armeabi-v7a-release.apk",
            True,
        ),
        (
            "APP-GOOGLE-[U]NIVERSAL-RELEASE.APK",
            "app-google-universal-release.apk",
            True,
        ),
        (
            "app-fdroid-[invalid-release.apk",
            "app-foss-universal-release.apk",
            True,
        ),
        (
            "app-fdroid-[invalid-release.apk",
            "app-foss-arm64-v8a-release.apk",
            False,
        ),
    ],
)
def test_stable_character_class_abi_patterns(
    make_downloader, pattern, asset_name, expected
):
    dl = make_downloader([pattern])
    assert dl.should_download_asset(asset_name) is expected


@pytest.mark.parametrize(
    "pattern,asset_name,expected",
    [
        ("app-google-release.apk", "app-google-universal-release.apk", True),
        ("app-google-release.apk", "meshtastic.apk", True),
        ("app-google-release.apk", "app-google-arm64-v8a-release.apk", False),
        ("app-foss-release.apk", "app-foss-universal-release.apk", True),
        ("app-foss-release.apk", "app-foss-arm64-v8a-release.apk", False),
        ("app-foss-release.apk", "app-google-universal-release.apk", False),
        ("APP-FOSS-UNIVERSAL-RELEASE.APK", "app-fdroid-universal-release.apk", True),
        ("app-foss-universal-release.apk", "APP-FDROID-UNIVERSAL-RELEASE.APK", True),
    ],
)
def test_stable_default_universal_and_case_insensitive_matching(
    make_downloader, pattern, asset_name, expected
):
    dl = make_downloader([pattern])
    assert dl.should_download_asset(asset_name) is expected


def test_stable_legacy_meshtastic_apk_matches_google_universal_assets(make_downloader):
    dl = make_downloader(["meshtastic.apk"])
    assert dl.should_download_asset("meshtastic.apk") is True
    assert dl.should_download_asset("meshtastic-app.apk") is True
    assert dl.should_download_asset("app-google-universal-release.apk") is True
    assert dl.should_download_asset("app-google-release.apk") is True
    assert dl.should_download_asset("app-google-arm64-v8a-release.apk") is False
    assert dl.should_download_asset("app-foss-universal-release.apk") is False


def test_stable_google_pattern_matches_legacy_meshtastic_apk(make_downloader):
    dl = make_downloader(["app-google-universal-release.apk"])
    assert dl.should_download_asset("meshtastic.apk") is True
    assert dl.should_download_asset("app-google-release.apk") is True
    assert dl.should_download_asset("app-google-arm64-v8a-release.apk") is False


@pytest.mark.parametrize("pattern", ["app-fdroid-release.apk", "fdroidRelease.apk"])
def test_legacy_fdroid_generic_pattern_matches_all_fdroid_foss_abis_stable(
    make_downloader, pattern
):
    dl = make_downloader([pattern])
    assets = [
        "app-foss-universal-release.apk",
        "app-foss-arm64-v8a-release.apk",
        "app-foss-armeabi-v7a-release.apk",
        "androidApp-fdroid-arm64-v8a-release.apk",
        "app-fdroid-universal-release.apk",
    ]
    for asset_name in assets:
        assert dl.should_download_asset(asset_name) is True
    assert dl.should_download_asset("app-google-universal-release.apk") is False
    assert dl.should_download_asset("app-google-arm64-v8a-release.apk") is False

    release = _make_release(*[*assets, "app-google-arm64-v8a-release.apk"])
    assert [asset.name for asset in dl.get_selected_assets(release)] == assets


@pytest.mark.parametrize(
    "pattern", ["app-foss-universal-release.apk", "app-fdroid-universal-release.apk"]
)
def test_explicit_universal_pattern_does_not_broaden_stable(make_downloader, pattern):
    dl = make_downloader([pattern])
    assert dl.should_download_asset("app-foss-universal-release.apk") is True
    assert dl.should_download_asset("app-foss-arm64-v8a-release.apk") is False
    assert dl.should_download_asset("app-foss-armeabi-v7a-release.apk") is False

    release = _make_release(
        "app-foss-universal-release.apk",
        "app-foss-arm64-v8a-release.apk",
        "app-foss-armeabi-v7a-release.apk",
    )
    assert [asset.name for asset in dl.get_selected_assets(release)] == [
        "app-foss-universal-release.apk"
    ]


@pytest.mark.parametrize(
    "pattern", ["app-foss-arm64-v8a-release.apk", "app-fdroid-arm64-v8a-release.apk"]
)
def test_explicit_split_pattern_does_not_broaden_stable(make_downloader, pattern):
    dl = make_downloader([pattern])
    assert dl.should_download_asset("app-foss-arm64-v8a-release.apk") is True
    assert dl.should_download_asset("app-foss-armeabi-v7a-release.apk") is False
    assert dl.should_download_asset("app-foss-universal-release.apk") is False

    release = _make_release(
        "app-foss-arm64-v8a-release.apk",
        "app-foss-armeabi-v7a-release.apk",
        "app-foss-universal-release.apk",
    )
    assert [asset.name for asset in dl.get_selected_assets(release)] == [
        "app-foss-arm64-v8a-release.apk"
    ]


@pytest.mark.parametrize("pattern", ["app-fdroid-release.apk", "fdroidRelease.apk"])
def test_snapshot_legacy_generic_pattern_matches_all_fdroid_foss_abis(
    make_downloader, pattern
):
    dl = make_downloader([pattern])
    release = _make_snapshot_release()
    selected = [asset.name for asset in dl.get_selected_snapshot_assets(release)]
    assert selected == [
        f"androidApp-{flavor}-{abi}-debug-100.apk"
        for flavor, abi in _SNAPSHOT_VARIANTS
        if flavor in {"fdroid", "foss"}
    ]


@pytest.mark.parametrize(
    "pattern", ["app-foss-universal-release.apk", "app-fdroid-universal-release.apk"]
)
def test_snapshot_explicit_universal_pattern_narrows_to_universal_abis(
    make_downloader, pattern
):
    dl = make_downloader([pattern])
    release = _make_snapshot_release()
    selected = [asset.name for asset in dl.get_selected_snapshot_assets(release)]
    assert selected == [
        "androidApp-fdroid-universal-debug-100.apk",
        "androidApp-foss-universal-debug-100.apk",
    ]


def test_snapshot_explicit_split_pattern_does_not_broaden(make_downloader):
    dl = make_downloader(["app-foss-arm64-v8a-release.apk"])
    release = _make_snapshot_release()
    selected = [asset.name for asset in dl.get_selected_snapshot_assets(release)]
    assert selected == [
        "androidApp-fdroid-arm64-v8a-debug-100.apk",
        "androidApp-foss-arm64-v8a-debug-100.apk",
    ]


def test_get_selected_assets_filters_recognized_selected_assets(make_downloader):
    dl = make_downloader(["app-foss-universal-release.apk"])
    release = _make_release(
        "app-foss-universal-release.apk",
        "app-foss-arm64-v8a-release.apk",
        "README.txt",
    )
    selected = dl.get_selected_assets(release)
    assert [asset.name for asset in selected] == ["app-foss-universal-release.apk"]


def test_get_selected_assets_wildcard_star_selects_recognized_assets(make_downloader):
    dl = make_downloader(["*"])
    release = _make_release(
        "app-foss-universal-release.apk",
        "Meshtastic.Desktop-2.8.3.dmg",
        "README.txt",
    )
    selected = dl.get_selected_assets(release)
    assert [asset.name for asset in selected] == [
        "app-foss-universal-release.apk",
        "Meshtastic.Desktop-2.8.3.dmg",
    ]


@pytest.mark.parametrize(
    "pattern,release_name,abi",
    [
        (
            "app-fdroid-arm64-v8a-release.apk",
            "app-foss-universal-release.apk",
            "arm64-v8a",
        ),
        (
            "app-foss-armeabi-v7a-release.apk",
            "androidApp-fdroid-universal-release.apk",
            "armeabi-v7a",
        ),
        (
            "app-fdroid-[a]rm64-v8a-release.apk",
            "app-foss-universal-release.apk",
            "arm64-v8a",
        ),
    ],
)
def test_get_selected_assets_split_pattern_uses_universal_fallback(
    make_downloader, caplog, pattern, release_name, abi
):
    dl = make_downloader([pattern])
    release = _make_release(release_name)
    with caplog.at_level(logging.WARNING):
        selected = dl.get_selected_assets(release)
    assert [asset.name for asset in selected] == [release_name]
    messages = " | ".join(record.getMessage() for record in caplog.records)
    assert pattern in messages
    assert abi in messages
    assert release_name in messages
    assert "universal" in messages.lower()


def test_get_selected_assets_universal_fallback_added_once(make_downloader, caplog):
    dl = make_downloader(
        [
            "app-fdroid-arm64-v8a-release.apk",
            "app-foss-armeabi-v7a-release.apk",
        ]
    )
    release = _make_release("app-foss-universal-release.apk")
    with caplog.at_level(logging.WARNING):
        selected = dl.get_selected_assets(release)
    assert [asset.name for asset in selected] == ["app-foss-universal-release.apk"]
    messages = " | ".join(record.getMessage() for record in caplog.records)
    assert "app-fdroid-arm64-v8a-release.apk" in messages
    assert "app-foss-armeabi-v7a-release.apk" in messages


def test_get_selected_assets_matching_split_does_not_add_universal(
    make_downloader, caplog
):
    dl = make_downloader(["app-fdroid-arm64-v8a-release.apk"])
    release = _make_release(
        "app-foss-arm64-v8a-release.apk",
        "app-foss-universal-release.apk",
    )
    with caplog.at_level(logging.WARNING):
        selected = dl.get_selected_assets(release)
    assert [asset.name for asset in selected] == ["app-foss-arm64-v8a-release.apk"]
    assert not any(
        "fallback" in record.getMessage().lower() for record in caplog.records
    )


def test_get_selected_assets_split_without_match_or_universal_returns_empty(
    make_downloader, caplog
):
    dl = make_downloader(["app-fdroid-arm64-v8a-release.apk"])
    release = _make_release(
        "app-google-universal-release.apk",
        "app-foss-armeabi-v7a-release.apk",
    )
    with caplog.at_level(logging.WARNING):
        selected = dl.get_selected_assets(release)
    assert selected == []
    assert not any(
        "fallback" in record.getMessage().lower() for record in caplog.records
    )


@pytest.mark.parametrize("exclude", ["*universal*", "*foss*"])
def test_get_selected_assets_exclusions_apply_to_universal_fallback(
    make_downloader, exclude
):
    dl = make_downloader(
        ["app-fdroid-arm64-v8a-release.apk"],
        excludes=[exclude],
    )
    release = _make_release("app-foss-universal-release.apk")
    assert dl.get_selected_assets(release) == []


def test_is_release_complete_agrees_with_universal_fallback(
    make_downloader, tmp_path, mocker
):
    dl = make_downloader(["app-fdroid-arm64-v8a-release.apk"])
    asset = Asset(
        name="app-foss-universal-release.apk",
        download_url="https://example.invalid/app-foss-universal-release.apk",
        size=4,
    )
    release = Release(tag_name="v2.8.6", prerelease=False, assets=[asset])
    version_dir = Path(tmp_path) / "downloads" / APP_DIR_NAME / "v2.8.6"
    version_dir.mkdir(parents=True)
    mocker.patch.object(dl, "_resolve_release_dir", return_value=str(version_dir))
    complete = mocker.patch.object(
        dl, "_is_asset_complete_for_target", return_value=True
    )
    assert dl.is_release_complete(release) is True
    complete.assert_called_once_with(str(version_dir / asset.name), asset)


def test_describe_unmatched_client_app_selection_reports_pattern_and_fallback(
    make_downloader,
):
    dl = make_downloader(["app-fdroid-arm64-v8a-release.apk"])
    release = _make_release(
        "app-foss-universal-release.apk",
        "app-google-arm64-v8a-release.apk",
    )
    report = dl.describe_unmatched_client_app_selection(release)
    assert report is not None
    assert "'app-fdroid-arm64-v8a-release.apk'" in report
    assert "arm64-v8a" in report
    assert "app-foss-universal-release.apk" in report
    assert "app-google-arm64-v8a-release.apk" in report
    assert "fallback" in report.lower()
    assert [asset.name for asset in dl.get_selected_assets(release)] == [
        "app-foss-universal-release.apk"
    ]


def test_describe_unmatched_client_app_selection_reports_without_fallback(
    make_downloader,
):
    dl = make_downloader(["app-foss-x86-release.apk"])
    release = _make_release("app-google-universal-release.apk")
    report = dl.describe_unmatched_client_app_selection(release)
    assert report is not None
    assert "app-foss-x86-release.apk" in report
    assert "app-google-universal-release.apk" in report
    assert "fallback" not in report.lower()


def test_describe_unmatched_client_app_selection_reports_only_unmatched_patterns(
    make_downloader,
):
    dl = make_downloader(
        [
            "app-fdroid-universal-release.apk",
            "app-fdroid-arm64-v8a-release.apk",
        ]
    )
    release = _make_release("app-foss-universal-release.apk")
    report = dl.describe_unmatched_client_app_selection(release)
    assert report is not None
    assert "app-fdroid-arm64-v8a-release.apk" in report
    assert "app-fdroid-universal-release.apk" not in report
    assert "app-foss-universal-release.apk" in report
    assert "universal fallback" in report.lower()


def test_describe_unmatched_client_app_selection_returns_none_cases(make_downloader):
    matched = make_downloader(["app-fdroid-universal-release.apk"])
    assert (
        matched.describe_unmatched_client_app_selection(
            _make_release("app-foss-universal-release.apk")
        )
        is None
    )

    wildcard = make_downloader(["*"])
    assert (
        wildcard.describe_unmatched_client_app_selection(
            _make_release("app-foss-universal-release.apk")
        )
        is None
    )

    empty = make_downloader([])
    assert (
        empty.describe_unmatched_client_app_selection(
            _make_release("app-foss-universal-release.apk")
        )
        is None
    )

    none_dl = make_downloader(["app-fdroid-universal-release.apk"])
    none_dl.config["SELECTED_APP_ASSETS"] = None
    assert (
        none_dl.describe_unmatched_client_app_selection(
            _make_release("app-foss-universal-release.apk")
        )
        is None
    )

    no_assets = make_downloader(["app-fdroid-arm64-v8a-release.apk"])
    assert (
        no_assets.describe_unmatched_client_app_selection(_make_release("README.txt"))
        is None
    )


def test_desktop_selection_remains_unaffected(make_downloader, tmp_path):
    dl = make_downloader(["meshtastic.dmg", "app-foss-universal-release.apk"])
    assert dl.should_download_asset("Meshtastic.Desktop-2.8.3.dmg") is True
    assert dl.should_download_asset("Meshtastic-2.8.6.msi") is False
    assert dl.should_download_asset("app-foss-universal-release.apk") is True
    assert dl.should_download_asset("app-google-universal-release.apk") is False

    release = _make_release(
        "Meshtastic.Desktop-2.8.3.dmg",
        "app-foss-universal-release.apk",
        "app-google-universal-release.apk",
    )
    assert [asset.name for asset in dl.get_selected_assets(release)] == [
        "Meshtastic.Desktop-2.8.3.dmg",
        "app-foss-universal-release.apk",
    ]

    desktop = make_downloader(
        ["meshtastic.dmg", "app-foss-universal-release.apk"],
        cls=MeshtasticDesktopDownloader,
    )
    assert desktop.should_download_asset("Meshtastic.Desktop-2.8.3.dmg") is True
    assert desktop.should_download_asset("app-foss-universal-release.apk") is False


def test_stable_selection_patterns_use_union_semantics(make_downloader):
    """Multiple configured patterns must combine matches with OR semantics."""
    dl = make_downloader(["app-google-release.apk", "app-google-arm64-v8a-release.apk"])
    release = _make_release(
        "app-google-universal-release.apk",
        "app-google-arm64-v8a-release.apk",
        "app-google-armeabi-v7a-release.apk",
    )
    assert [asset.name for asset in dl.get_selected_assets(release)] == [
        "app-google-universal-release.apk",
        "app-google-arm64-v8a-release.apk",
    ]

    wildcard = make_downloader(["*.apk", "app-foss-arm64-v8a-release.apk"])
    wildcard_release = _make_release(
        "app-foss-universal-release.apk",
        "app-foss-arm64-v8a-release.apk",
        "app-foss-armeabi-v7a-release.apk",
    )
    assert [asset.name for asset in wildcard.get_selected_assets(wildcard_release)] == [
        "app-foss-universal-release.apk",
        "app-foss-arm64-v8a-release.apk",
        "app-foss-armeabi-v7a-release.apk",
    ]


def test_snapshot_selection_patterns_use_union_semantics(make_downloader):
    """Snapshot APK matching must also combine patterns with OR semantics."""
    dl = make_downloader(["*.apk", "app-foss-arm64-v8a-release.apk"])
    release = Release(
        tag_name="snapshot",
        prerelease=True,
        assets=[
            Asset(
                name="androidApp-foss-universal-debug-100.apk",
                download_url="https://example.invalid/universal.apk",
                size=4,
            ),
            Asset(
                name="androidApp-foss-arm64-v8a-debug-100.apk",
                download_url="https://example.invalid/arm64.apk",
                size=4,
            ),
        ],
    )
    assert [asset.name for asset in dl.get_selected_snapshot_assets(release)] == [
        "androidApp-foss-universal-debug-100.apk",
        "androidApp-foss-arm64-v8a-debug-100.apk",
    ]


def test_snapshot_split_pattern_uses_universal_fallback(make_downloader, caplog):
    """A missing snapshot ABI falls back to the same-flavor universal APK."""
    dl = make_downloader(["app-fdroid-arm64-v8a-release.apk"])
    release = Release(
        tag_name="snapshot",
        prerelease=True,
        assets=[
            Asset(
                name="androidApp-foss-universal-debug-100.apk",
                download_url="https://example.invalid/universal.apk",
                size=4,
            )
        ],
    )
    with caplog.at_level(logging.WARNING):
        selected = dl.get_selected_snapshot_assets(release)
    assert [asset.name for asset in selected] == [
        "androidApp-foss-universal-debug-100.apk"
    ]
    messages = " | ".join(record.getMessage() for record in caplog.records)
    assert "app-fdroid-arm64-v8a-release.apk" in messages
    assert "arm64-v8a" in messages
    assert "universal" in messages.lower()


@pytest.mark.parametrize("exclude", ["*universal*", "*foss*"])
def test_snapshot_universal_fallback_honors_exclusions(make_downloader, exclude):
    """Excluded universal assets are not added by snapshot fallback."""
    dl = make_downloader(
        ["app-fdroid-arm64-v8a-release.apk"],
        excludes=[exclude],
    )
    release = Release(
        tag_name="snapshot",
        prerelease=True,
        assets=[
            Asset(
                name="androidApp-foss-universal-debug-100.apk",
                download_url="https://example.invalid/universal.apk",
                size=4,
            )
        ],
    )
    assert dl.get_selected_snapshot_assets(release) == []


def test_stable_character_class_pattern_matches_multiple_abis(make_downloader):
    """A character class matching several ABIs must not narrow to the first one."""
    dl = make_downloader(["app-foss-[au]*-release.apk"])
    assets = [
        "app-foss-arm64-v8a-release.apk",
        "app-foss-armeabi-v7a-release.apk",
        "app-foss-universal-release.apk",
    ]
    for asset_name in assets:
        assert dl.should_download_asset(asset_name) is True
    assert dl.should_download_asset("app-google-arm64-v8a-release.apk") is False
    release = _make_release(*assets, "app-google-arm64-v8a-release.apk")
    assert [asset.name for asset in dl.get_selected_assets(release)] == assets


def test_snapshot_fallback_selection_suppresses_all_excluded_warning(
    make_downloader, caplog
):
    """Fallback selections count as selected for the all-excluded warning."""
    dl = make_downloader(
        ["app-google-universal-release.apk", "app-foss-arm64-v8a-release.apk"],
        excludes=["*google*"],
    )
    release = Release(
        tag_name="snapshot",
        prerelease=True,
        assets=[
            Asset(
                name="androidApp-google-universal-debug-100.apk",
                download_url="https://example.invalid/google.apk",
                size=4,
            ),
            Asset(
                name="androidApp-foss-universal-debug-100.apk",
                download_url="https://example.invalid/foss.apk",
                size=4,
            ),
        ],
    )
    with caplog.at_level(logging.WARNING):
        selected = dl.get_selected_snapshot_assets(release)
    assert [asset.name for asset in selected] == [
        "androidApp-foss-universal-debug-100.apk"
    ]
    assert "removed by exclusion" not in caplog.text
