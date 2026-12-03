"""設定の fail-closed と安全装置（最重要）。"""
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from app import config, safety
from app.safety import UnsafeWriteError
from conftest import make_settings

PROD = config.PROD_SPREADSHEET_ID_FIXED
STAGING = "staging-sheet-id"
APP_DIR = Path(__file__).resolve().parents[1] / "app"


def test_staging_settings_are_valid(settings):
    assert settings.is_staging and settings.db_spreadsheet_id == STAGING


@pytest.mark.parametrize("overrides", [
    {"prod_spreadsheet_id": "some-other-sheet"},
    {"gcal_calendar_id": "someone@lineworks-local.info"},
    {"staging_spreadsheet_id": ""},
    {"staging_spreadsheet_id": PROD},
    {"bootstrap_admins": ""},
    {"bootstrap_admins": "owner@gmail.com"},
    {"delegate_email": "owner@gmail.com"},
    {"public_origin": "http://leader.lineworks-local.net"},
    {"public_origin": "https://leader.lineworks-local.net/"},
    {"portal_url": "javascript:alert(1)"},
    {"session_secret": "short"},
    {"fernet_key": "not-a-key"},
    {"db_sheet_timezone": "Mars/Base"},
])
def test_bad_settings_do_not_start(overrides):
    with pytest.raises(ValidationError):
        make_settings(**overrides)


def test_production_settings():
    s = make_settings(app_env="production", staging_spreadsheet_id="")
    assert s.db_spreadsheet_id == PROD
    with pytest.raises(ValidationError):
        make_settings(app_env="production", staging_spreadsheet_id=PROD)


def test_staging_never_writes_production_sheet(settings):
    for tab in ("03_Events", "04_DaySettings", "05_Notes", "01_Settings"):
        with pytest.raises(UnsafeWriteError):
            safety.assert_writable(PROD, tab, "row_sync", settings)
        assert safety.assert_writable(STAGING, tab, "row_sync", settings) == STAGING


def test_production_writes_only_production_sheet():
    s = make_settings(app_env="production", staging_spreadsheet_id=STAGING)
    assert safety.assert_writable(PROD, "03_Events", "row_sync", s) == PROD
    with pytest.raises(UnsafeWriteError):
        safety.assert_writable(STAGING, "03_Events", "row_sync", s)


@pytest.mark.parametrize("tab,purpose", [
    ("02_Users", "row_sync"), ("Other", "row_sync"), ("03_Events", "master_sync"), ("03_Events", "unknown"),
])
def test_tabs_and_purposes_are_allowlisted(settings, tab, purpose):
    with pytest.raises(UnsafeWriteError):
        safety.assert_writable(STAGING, tab, purpose, settings)


def _update(sheet_id, row, col, n_rows=1, n_cols=1):
    return {"updateCells": {"start": {"sheetId": sheet_id, "rowIndex": row, "columnIndex": col},
                            "rows": [{"values": [{} for _ in range(n_cols)]} for _ in range(n_rows)],
                            "fields": "userEnteredValue"}}


def test_write_requests_allowlist():
    safety.assert_write_requests([_update(7, 10, 0, 1, 21)], "03_Events", 7)
    safety.assert_write_requests([{"appendDimension": {"sheetId": 7, "dimension": "ROWS", "length": 5}}], "03_Events", 7)
    bad = [
        [{"deleteDimension": {"range": {"sheetId": 7}}}],
        [{"appendDimension": {"sheetId": 7, "dimension": "COLUMNS", "length": 1}}],
        [_update(8, 10, 0)],
        [{"updateCells": {"range": {"sheetId": 7}, "fields": "*"}}],
        [{"insertDimension": {"range": {"sheetId": 7}}}],
        [],
    ]
    for requests in bad:
        with pytest.raises(UnsafeWriteError):
            safety.assert_write_requests(requests, "03_Events", 7)


def test_settings_tab_only_one_value_cell():
    safety.assert_write_requests([_update(3, 30, 1)], "01_Settings", 3)  # B31
    for req in (_update(3, 30, 0), _update(3, 30, 1, 1, 2), _update(3, 5, 1), _update(3, 6, 1), _update(3, 4, 1),
                _update(3, 0, 1), {"appendDimension": {"sheetId": 3, "dimension": "ROWS", "length": 1}}):
        with pytest.raises(UnsafeWriteError):
            safety.assert_write_requests([req], "01_Settings", 3)


def test_only_last_sync_key_is_writable():
    assert safety.assert_setting_key("gcal_last_sync_at") == "gcal_last_sync_at"
    for key in ("gcal_sync_token", "gcal_calendar_id", "vps_migrated_to_url", ""):
        with pytest.raises(UnsafeWriteError):
            safety.assert_setting_key(key)


def test_calendar_is_read_only_and_allowlisted(settings):
    assert safety.assert_readable_calendar("President@lineworks-local.info", settings) == config.GCAL_CALENDAR_ID_FIXED
    for cid in ("someone@lineworks-local.info", "", "a/b"):
        with pytest.raises(UnsafeWriteError):
            safety.assert_readable_calendar(cid, settings)


def test_verify_startup_passes_for_both_envs(settings):
    safety.verify_startup(settings)
    safety.verify_startup(make_settings(app_env="production", staging_spreadsheet_id=""))


def test_ids_are_written_only_in_config():
    """本番のシート ID・scriptId は config.py にだけ書く（ほかのモジュールに直書きしない）。"""
    ids = [config.PROD_SPREADSHEET_ID_FIXED, config.PROD_GAS_SCRIPT_ID_FIXED]
    for path in APP_DIR.rglob("*.py"):
        if path.name == "config.py":
            continue
        text = path.read_text(encoding="utf-8")
        for value in ids:
            assert value not in text, f"{path} に本番の ID が直書きされています"


def test_no_write_methods_to_calendar_or_drive():
    """カレンダーへの書き込み・Drive・Gmail の API をどこにも書かない。"""
    pattern = re.compile(r'"(POST|PUT|PATCH|DELETE)"|gmail|googleapis\.com/drive|upload/drive', re.I)
    text = (APP_DIR / "services" / "calendar_api.py").read_text(encoding="utf-8")
    assert not pattern.search(text)
    for path in APP_DIR.rglob("*.py"):
        assert "googleapis.com/drive" not in path.read_text(encoding="utf-8")
        assert "gmail.googleapis" not in path.read_text(encoding="utf-8")
