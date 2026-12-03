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
    safety.assert_write_requests([_update(3, 30, 1)], "01_Settings", 3, settings_row=31)  # B31
    for req in (_update(3, 30, 0), _update(3, 30, 1, 1, 2), _update(3, 5, 1), _update(3, 6, 1), _update(3, 4, 1),
                _update(3, 0, 1), {"appendDimension": {"sheetId": 3, "dimension": "ROWS", "length": 1}}):
        with pytest.raises(UnsafeWriteError):
            safety.assert_write_requests([req], "01_Settings", 3, settings_row=31)


def test_settings_tab_only_the_last_sync_row():
    """01_Settings に書けるのは、DB に写したシートで gcal_last_sync_at がある行の B 列だけ（ほかの行の B 列は止める）。"""
    with pytest.raises(UnsafeWriteError):
        safety.assert_write_requests([_update(3, 30, 1)], "01_Settings", 3)  # 行が決まっていない
    with pytest.raises(UnsafeWriteError):
        safety.assert_write_requests([_update(3, 8, 1)], "01_Settings", 3, settings_row=31)  # B9（ほかのキー）
    with pytest.raises(UnsafeWriteError):
        safety.assert_write_requests([_update(3, 12, 1)], "01_Settings", 3, settings_row=31)  # B13（種別マスタ）


def test_settings_row_for_comes_from_db_copy(db):
    from app.models import SheetSetting

    db.add_all([SheetSetting(sheet_row=9, key="gcal_last_sync_at", value="x", value_kind="string"),
                SheetSetting(sheet_row=20, key="gcal_last_sync_at", value="y", value_kind="string"),
                SheetSetting(sheet_row=3, key="gcal_sync_enabled", value="TRUE", value_kind="bool")])
    db.commit()
    assert safety.settings_row_for(db) == 9
    with pytest.raises(UnsafeWriteError):
        safety.settings_row_for(db, "gcal_sync_enabled")


@pytest.mark.parametrize("tab,row_index", [
    ("03_Events", 0), ("03_Events", 4), ("04_DaySettings", 0), ("05_Notes", 0),
])
def test_header_rows_of_row_tabs_are_not_writable(tab, row_index):
    """03 の 1〜5 行目、04・05 の 1 行目（見出し）への行単位の書き込みは止める。"""
    with pytest.raises(UnsafeWriteError):
        safety.assert_write_requests([_update(7, row_index, 0, 1, 3)], tab, 7)
    # 2 行以上にまたがって見出しに入る書き込みも止める
    with pytest.raises(UnsafeWriteError):
        safety.assert_write_requests([_update(7, max(row_index - 1, 0), 0, 3, 3)], tab, 7)


def test_header_rewrite_only_with_explicit_flag():
    """癖 9 の見出しの書き直し（03 の 5 行目）だけは allow_header_rewrite=True で通る。ほかの見出しの行は通らない。"""
    safety.assert_write_requests([_update(7, 4, 0, 1, 21)], "03_Events", 7, allow_header_rewrite=True)
    for tab, row_index in (("03_Events", 0), ("03_Events", 3), ("05_Notes", 0)):
        with pytest.raises(UnsafeWriteError):
            safety.assert_write_requests([_update(7, row_index, 0)], tab, 7, allow_header_rewrite=True)
    with pytest.raises(UnsafeWriteError):
        safety.assert_write_requests([_update(7, 4, 0, 2, 21)], "03_Events", 7, allow_header_rewrite=True)


def test_sheets_api_private_call_is_not_used_outside():
    """SheetsApi._call は sheets_api.py の外から使わない（新しいシートを作るのは create_spreadsheet だけ）。"""
    root = APP_DIR.parent
    pattern = re.compile(r"\._call\(")
    for folder in (root / "app", root / "tools"):
        for path in folder.rglob("*.py"):
            if path.name == "sheets_api.py":
                continue
            assert not pattern.search(path.read_text(encoding="utf-8")), f"{path} が _call を使っています"


def test_session_defaults_are_short():
    """ログインの持ち時間の既定は 14 日・無操作 168 時間（ディレクター判断）。"""
    from app.config import Settings

    assert Settings.model_fields["session_max_age_days"].default == 14
    assert Settings.model_fields["session_idle_hours"].default == 168
    example = (APP_DIR.parent.parent / ".env.example").read_text(encoding="utf-8")
    assert "SESSION_MAX_AGE_DAYS=14" in example and "SESSION_IDLE_HOURS=168" in example
    compose = (APP_DIR.parent.parent / "docker-compose.yml").read_text(encoding="utf-8")
    assert "${SESSION_MAX_AGE_DAYS:-14}" in compose and "${SESSION_IDLE_HOURS:-168}" in compose


def test_staging_placeholder_starts_without_sheets():
    """STAGING_SPREADSHEET_ID が仮の値でも staging は起動でき、シートへは書かない。"""
    s = make_settings(staging_spreadsheet_id=config.STAGING_SPREADSHEET_ID_PLACEHOLDER)
    assert s.sheets_enabled is False
    safety.verify_startup(s)
    with pytest.raises(UnsafeWriteError):
        safety.assert_writable(config.STAGING_SPREADSHEET_ID_PLACEHOLDER, "03_Events", "row_sync", s)
    assert make_settings().sheets_enabled is True
    # production では仮の値の扱いは無い（本番のシートを使う）
    assert make_settings(app_env="production", staging_spreadsheet_id="").sheets_enabled is True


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
