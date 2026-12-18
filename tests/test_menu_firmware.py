import json

import pytest

from fetchtastic import menu_firmware

pytestmark = [pytest.mark.user_interface]


@pytest.fixture
def mock_firmware_assets():
    """
    Test fixture: returns a list of mock asset records.

    Each item is a dict with a "name" key representing a filename. The list includes three firmware ZIP filenames and one non-firmware file (used to verify filtering/handling in tests).

    Returns:
        list[dict]: Mock asset records, e.g. [{"name": "firmware-rak4631-2.7.4.c1f4f79.zip"}, ...].
    """
    return [
        {"name": "firmware-rak4631-2.7.4.c1f4f79.zip"},
        {"name": "firmware-tbeam-2.7.4.c1f4f79.zip"},
        {"name": "firmware-heltec-v3-2.7.4.c1f4f79.zip"},
        {"name": "some-other-file.txt"},
    ]


def test_fetch_firmware_assets(mocker, mock_firmware_assets):
    """Test fetching firmware assets from GitHub."""
    mock_response = mocker.MagicMock()
    mock_response.json.return_value = [{"assets": mock_firmware_assets}]
    mock_make_request = mocker.patch(
        "fetchtastic.menu_firmware.make_github_api_request"
    )
    mock_make_request.return_value = mock_response

    assets = menu_firmware.fetch_firmware_assets()

    assert len(assets) == 3
    assert "firmware-rak4631-2.7.4.c1f4f79.zip" in assets
    assert "firmware-tbeam-2.7.4.c1f4f79.zip" in assets
    assert "some-other-file.txt" not in assets


def test_fetch_firmware_assets_lists_only_zip_archives(mocker):
    """The menu offers every ZIP archive; manifests and non-zip files are excluded."""
    mock_response = mocker.MagicMock()
    mock_response.json.return_value = [
        {
            "assets": [
                {"name": "firmware-esp32s3-2.7.26.54e0d8d.zip"},
                {"name": "firmware-rak4631-2.7.4.c1f4f79.zip"},
                {"name": "FIRMWARE-ESP32-2.7.26.54E0D8D-OTA.ZIP"},
                {"name": "debug-elfs-nrf52840-2.7.26.54e0d8d.zip"},
                {"name": "meshtasticd-2.7.26.29100.local54e0d8d-src.zip"},
                {"name": "platformio-deps-2.7.26.zip"},
                {"name": "littlefs-2.7.26.zip"},
                {"name": "firmware-2.7.26.54e0d8d.json"},
                {"name": "firmware-2.7.26.54e0d8d.msi"},
                {"name": "meshtasticd_2.7.26.29100.local54e0d8d_amd64.deb"},
                {"name": "some-other-file.txt"},
            ]
        }
    ]
    mocker.patch(
        "fetchtastic.menu_firmware.make_github_api_request", return_value=mock_response
    )

    assets = menu_firmware.fetch_firmware_assets()

    assert assets == [
        "FIRMWARE-ESP32-2.7.26.54E0D8D-OTA.ZIP",
        "debug-elfs-nrf52840-2.7.26.54e0d8d.zip",
        "firmware-esp32s3-2.7.26.54e0d8d.zip",
        "firmware-rak4631-2.7.4.c1f4f79.zip",
        "littlefs-2.7.26.zip",
        "meshtasticd-2.7.26.29100.local54e0d8d-src.zip",
        "platformio-deps-2.7.26.zip",
    ]


@pytest.mark.parametrize(
    "filename, expected",
    [
        ("firmware-rak4631-2.7.4.c1f4f79.zip", "firmware-rak4631.zip"),
        ("firmware-heltec-v3-2.7.4.c1f4f79.zip", "firmware-heltec-v3.zip"),
        ("meshtasticd_2.5.13.1a06f88_amd64.deb", "meshtasticd_amd64.deb"),
    ],
)
def test_extract_base_name(filename, expected):
    """Test the base name extraction logic."""
    assert menu_firmware.extract_base_name(filename) == expected


def test_select_assets(mocker):
    """Test the user asset selection logic."""
    mock_pick = mocker.patch("fetchtastic.menu_firmware.pick")
    assets = ["firmware-rak4631-2.7.4.c1f4f79.zip", "firmware-tbeam-2.7.4.c1f4f79.zip"]

    # 1. User selects one asset
    mock_pick.return_value = [("firmware-rak4631-2.7.4.c1f4f79.zip", 0)]
    selected = menu_firmware.select_assets(assets)
    assert selected == {"selected_assets": ["firmware-rak4631.zip"]}

    # 2. User selects nothing
    mock_pick.return_value = []
    selected = menu_firmware.select_assets(assets)
    assert selected is None


def test_select_assets_empty_returns_none_without_picker(mocker, capsys):
    """An empty asset list is reported without invoking the menu or traceback."""
    mock_pick = mocker.patch("fetchtastic.menu_firmware.pick")

    assert menu_firmware.select_assets([]) is None

    mock_pick.assert_not_called()
    assert "No firmware files found" in capsys.readouterr().out


def test_run_menu_empty_assets_reports_without_traceback(mocker, capsys):
    """A failed or empty firmware fetch returns cleanly instead of crashing pick."""
    mocker.patch("fetchtastic.menu_firmware.fetch_firmware_assets", return_value=[])
    mock_logger = mocker.patch("fetchtastic.menu_firmware.logger")

    assert menu_firmware.run_menu() is None

    mock_logger.exception.assert_not_called()
    assert "No firmware files found" in capsys.readouterr().out


def test_run_menu(mocker):
    """Test the main menu orchestration."""
    mock_fetch = mocker.patch(
        "fetchtastic.menu_firmware.fetch_firmware_assets", return_value=["asset1.zip"]
    )
    mock_select = mocker.patch(
        "fetchtastic.menu_firmware.select_assets",
        return_value={"selected_assets": ["base-pattern"]},
    )

    # 1. Successful flow
    result = menu_firmware.run_menu()
    assert result == {"selected_assets": ["base-pattern"]}
    mock_fetch.assert_called_once()
    mock_select.assert_called_once_with(["asset1.zip"])

    # 2. User selects nothing
    mock_select.return_value = None
    result = menu_firmware.run_menu()
    assert result is None


def test_fetch_firmware_assets_error_handling(mocker):
    """Test error handling in fetch_firmware_assets."""
    # Test JSON decode error
    mock_api_request = mocker.patch("fetchtastic.menu_firmware.make_github_api_request")
    mock_response = mocker.MagicMock()
    mock_response.json.side_effect = json.JSONDecodeError("Invalid JSON", "", 0)
    mock_api_request.return_value = mock_response

    assets = menu_firmware.fetch_firmware_assets()
    assert assets == []

    # Test non-list response
    mock_response.json.return_value = {"not": "a list"}
    mock_api_request.return_value = mock_response

    assets = menu_firmware.fetch_firmware_assets()
    assert assets == []

    # Test empty releases list
    mock_response.json.return_value = []
    mock_api_request.return_value = mock_response

    assets = menu_firmware.fetch_firmware_assets()
    assert assets == []


def test_run_menu_exception_handling(mocker):
    """Test exception handling in run_menu."""
    # Test exception during fetch
    mocker.patch(
        "fetchtastic.menu_firmware.fetch_firmware_assets",
        side_effect=Exception("Network error"),
    )

    result = menu_firmware.run_menu()
    assert result is None


def test_fetch_firmware_assets_debug_logging(mocker, mock_firmware_assets):
    """Test debug logging in fetch_firmware_assets."""
    mock_api_request = mocker.patch("fetchtastic.menu_firmware.make_github_api_request")
    mock_response = mocker.MagicMock()
    mock_response.json.return_value = [{"assets": mock_firmware_assets}]
    mock_api_request.return_value = mock_response
    mock_logger = mocker.patch("fetchtastic.menu_firmware.logger")

    assets = menu_firmware.fetch_firmware_assets()

    # Should log debug message about fetched releases
    mock_logger.debug.assert_called_with("Fetched 1 firmware releases from GitHub API")
    assert len(assets) == 3


def test_fetch_firmware_assets_debug_logging_no_list_response(mocker):
    """Test debug logging in fetch_firmware_assets when response is not a list."""
    mock_api_request = mocker.patch("fetchtastic.menu_firmware.make_github_api_request")
    mock_response = mocker.MagicMock()
    mock_response.json.return_value = {"not": "a list"}
    mock_api_request.return_value = mock_response
    mock_logger = mocker.patch("fetchtastic.menu_firmware.logger")

    assets = menu_firmware.fetch_firmware_assets()

    # Should not log debug message since response is not a list
    mock_logger.debug.assert_not_called()
    assert assets == []


def test_fetch_firmware_assets_invalid_assets_not_a_list(mocker):
    """Test fetch_firmware_assets when assets is not a list (lines 46-48)."""
    mock_api_request = mocker.patch("fetchtastic.menu_firmware.make_github_api_request")
    mock_response = mocker.MagicMock()
    # Return a release with assets that is not a list
    mock_response.json.return_value = [{"assets": "not_a_list_but_a_string"}]
    mock_api_request.return_value = mock_response
    mock_logger = mocker.patch("fetchtastic.menu_firmware.logger")

    assets = menu_firmware.fetch_firmware_assets()

    # Should log warning about invalid assets data
    mock_logger.warning.assert_called_with("Invalid assets data from GitHub API.")
    assert assets == []


def test_fetch_firmware_assets_invalid_assets_is_dict(mocker):
    """Test fetch_firmware_assets when assets is a dict instead of list (lines 46-48)."""
    mock_api_request = mocker.patch("fetchtastic.menu_firmware.make_github_api_request")
    mock_response = mocker.MagicMock()
    # Return a release with assets that is a dict
    mock_response.json.return_value = [{"assets": {"key": "value"}}]
    mock_api_request.return_value = mock_response
    mock_logger = mocker.patch("fetchtastic.menu_firmware.logger")

    assets = menu_firmware.fetch_firmware_assets()

    # Should log warning about invalid assets data
    mock_logger.warning.assert_called_with("Invalid assets data from GitHub API.")
    assert assets == []


def test_fetch_firmware_assets_invalid_assets_is_int(mocker):
    """Test fetch_firmware_assets when assets is an int instead of list (lines 46-48)."""
    mock_api_request = mocker.patch("fetchtastic.menu_firmware.make_github_api_request")
    mock_response = mocker.MagicMock()
    # Return a release with assets that is an int
    mock_response.json.return_value = [{"assets": 12345}]
    mock_api_request.return_value = mock_response
    mock_logger = mocker.patch("fetchtastic.menu_firmware.logger")

    assets = menu_firmware.fetch_firmware_assets()

    # Should log warning about invalid assets data
    mock_logger.warning.assert_called_with("Invalid assets data from GitHub API.")
    assert assets == []
