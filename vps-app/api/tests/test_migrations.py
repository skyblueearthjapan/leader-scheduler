"""alembic の 0001_initial_schema が models と食い違っていないか（SQLite で upgrade → 比較 → downgrade）。"""
from pathlib import Path

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect

from app.db import Base

API_DIR = Path(__file__).resolve().parents[1]

ALL_TABLES = {
    "events", "notes", "day_settings", "sync_state", "sheet_settings", "event_types", "event_statuses",
    "sheet_users", "sessions", "google_credentials", "idempotency_keys", "outbox", "job_runs", "audit_log",
}
# 03_Events の A〜U（21 列）と DB の列（仕様書 5-1）
EVENT_COLUMNS = [
    "gcal_event_id", "date", "start_time", "end_time", "is_all_day", "gcal_title", "gcal_location",
    "gcal_description", "gcal_updated", "gcal_status", "gcal_is_deleted", "board_title", "board_location",
    "board_memo", "type", "display_order", "pin", "hidden", "board_updated_at", "board_updated_by", "gcal_imported_at",
]


def _config(url: str) -> Config:
    cfg = Config(str(API_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(API_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", url)
    cfg.attributes["configure_logger"] = False
    return cfg


def test_revision_chain_is_linear():
    revisions = list(ScriptDirectory.from_config(_config("sqlite://")).walk_revisions())
    assert revisions[-1].revision == "0001_initial_schema" and revisions[-1].down_revision is None


def test_upgrade_matches_models_and_downgrade(tmp_path):
    url = f"sqlite:///{tmp_path / 'm.db'}"
    command.upgrade(_config(url), "head")
    engine = create_engine(url)
    with engine.connect() as conn:
        assert compare_metadata(MigrationContext.configure(conn), Base.metadata) == []
        tables = set(inspect(conn).get_table_names())
    assert ALL_TABLES <= tables
    columns = {c["name"] for c in inspect(engine).get_columns("events")}
    assert set(EVENT_COLUMNS) <= columns
    assert len(EVENT_COLUMNS) == 21
    command.downgrade(_config(url), "base")
    with engine.connect() as conn:
        assert not (ALL_TABLES & set(inspect(conn).get_table_names()))
    engine.dispose()
