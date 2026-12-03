"""環境変数の読み込み。必須の値が欠けている・危ない組み合わせのときは起動しない（fail-closed）。

業務用の ID を読むのはこのファイルだけ。本番の ID はコードにも定数として持ち、.env の値と照合する
（ほかのモジュールに ID を直書きしない。tests/test_config_safety.py が拒む）。

- APP_ENV=production: PROD_SPREADSHEET_ID が定数と同じでなければ起動しない。STAGING_SPREADSHEET_ID が
  本番と同じなら起動しない。
- APP_ENV=staging: STAGING_SPREADSHEET_ID が必須。本番の ID と同じなら起動しない。
- カレンダーは読むだけ（委任のスコープは calendar.readonly）。GCAL_CALENDAR_ID は定数と同じでなければ起動しない
  （ステージングも本番のカレンダーを読む。書かないので害がない）。
"""
from __future__ import annotations

import logging
import re
from functools import lru_cache
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cryptography.fernet import Fernet
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# ===== 本番の ID（.env の値と違えば起動しない） =====
# 本番スプレッドシート「社長予定表」（GAS が紐づくファイル。持ち主 imaizumi@）
PROD_SPREADSHEET_ID_FIXED = "1yml6-ty7NkD0AheNUwWAKwddt6Nhz-2KktJ8v3i38-I"
# 読むカレンダー（社長の Google カレンダー。読むだけ）
GCAL_CALENDAR_ID_FIXED = "president@lineworks-local.info"
# 本番 GAS の scriptId（切り替えの道具・照合の記録に使う。VPS は GAS を呼ばない）
PROD_GAS_SCRIPT_ID_FIXED = "16eHZ7rB0NOlLEdJILrs-SHFlHCOjiDCMhNv2QMXlAhD_1jPlslh0BlAT"

# 本番のファイルの ID（ステージングはどれも指してはいけない）
PRODUCTION_IDS: frozenset[str] = frozenset({PROD_SPREADSHEET_ID_FIXED, PROD_GAS_SCRIPT_ID_FIXED})

# ステージングの ID（ステージングのシートを作ったら、ディレクターがここに足す。本番がこれを指していれば書かない）
STAGING_SPREADSHEET_ID_KNOWN = "1IwaGepgBBqXFUzpz71nqrUsfGNvSl9SZRLH8BTRhyFY"
# ステージングのシートを作る前の仮の値。この値のとき staging は「シートへ書かない・読まない」で起動する
# （api は動く。worker の行の反映・マスタの取り込み・照合は止まる。カレンダー同期は移行済みの印が無いので動かない）
STAGING_SPREADSHEET_ID_PLACEHOLDER = "staging-sheet-not-created-yet"
KNOWN_STAGING_IDS: frozenset[str] = frozenset(i for i in (STAGING_SPREADSHEET_ID_KNOWN,) if i)

log = logging.getLogger(__name__)

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\Z")
_HTTPS_URL_RE = re.compile(r"^https://[^\s\"'<>]+\Z")


def split_emails(value: str | None) -> list[str]:
    """カンマ・改行・セミコロン区切りのメール。小文字にして空を除く。"""
    return [e.strip().lower() for e in re.split(r"[,\n;]", value or "") if e.strip()]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=None, extra="ignore", case_sensitive=False)

    app_env: Literal["staging", "production"]
    database_url: str = Field(min_length=1)
    public_origin: str = Field(min_length=1)

    # Google ログイン（このアプリ専用の OAuth クライアント「Leader Scheduler (VPS)」）
    google_oauth_client_id: str = Field(min_length=1)
    google_oauth_client_secret: str = Field(min_length=1)
    session_secret: str = Field(min_length=32)
    # ログインの持ち時間（ディレクター判断で 14 日・無操作 168 時間＝7 日）
    session_max_age_days: int = Field(default=14, ge=1, le=90)
    session_idle_hours: int = Field(default=168, ge=1, le=24 * 90)
    allowed_domain: str = Field(min_length=1)
    # オーナー（常に admin。委任の開始もこの人だけ）。空なら起動しない
    bootstrap_admins: str = Field(min_length=1)

    # 委任（DELEGATE_EMAIL の権限で Sheets と Calendar（読むだけ）を使う）
    fernet_key: str = Field(min_length=1)
    delegate_email: str = Field(min_length=1)

    # 業務用の ID（読むのはこのファイルだけ）
    prod_spreadsheet_id: str = Field(min_length=1)
    staging_spreadsheet_id: str = ""
    gcal_calendar_id: str = Field(min_length=1)

    # 画面のヘッダーの「社内ポータルへ移動」のリンク先（GET /api/config で返す）
    portal_url: str = Field(min_length=1)

    # スプレッドシートの時間帯（IANA 名。Sheets API の properties.timeZone を読んで決める。違えば行の反映を止める）
    db_sheet_timezone: str = Field(min_length=1)
    # シートに見える日時の文字（壁時計）の時間帯。GAS は Asia/Tokyo の壁時計の文字（'yyyy-MM-dd HH:mm:ss' など）を
    # setValues で書き、シートの時間帯（本番は Etc/GMT）の日時として入っている。値の読み書き（sheet_codec）はこちらを使う。
    # db_sheet_timezone は「シートの設定が変わっていないか」の照合だけに使う（2026-12-03、本番は Etc/GMT と判明）
    sheet_wall_timezone: str = "Asia/Tokyo"

    # シートへ書く前の関所（services/write_gate）: 01_Settings を読めた最後の時刻がこの分数より古ければ書かない
    sheet_write_gate_max_minutes: int = Field(default=10, ge=1, le=60)
    # 01_Settings（マスタ・設定）と 02_Users を読み直す間隔（分）
    master_sync_minutes: int = Field(default=5, ge=1, le=60)
    # カレンダーを読む間隔（分）。今の GAS と同じ 1 分
    calendar_sync_minutes: int = Field(default=1, ge=1, le=60)

    @field_validator("public_origin")
    @classmethod
    def _origin(cls, v: str) -> str:
        v = v.strip()
        if not v.startswith("https://") or v.endswith("/"):
            raise ValueError("PUBLIC_ORIGIN は https:// で始め、末尾に / を付けないでください")
        return v

    @field_validator("portal_url")
    @classmethod
    def _portal(cls, v: str) -> str:
        v = v.strip()
        if not _HTTPS_URL_RE.match(v):
            raise ValueError("PORTAL_URL は https:// で始まる URL にしてください")
        return v

    @field_validator("allowed_domain", "delegate_email", "gcal_calendar_id")
    @classmethod
    def _lower(cls, v: str) -> str:
        return v.strip().lower()

    @field_validator("prod_spreadsheet_id", "staging_spreadsheet_id")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()

    @field_validator("db_sheet_timezone", "sheet_wall_timezone")
    @classmethod
    def _tz(cls, v: str) -> str:
        v = v.strip()
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"DB_SHEET_TIMEZONE が時間帯の名前（IANA）ではありません: {v}") from exc
        return v

    @field_validator("fernet_key")
    @classmethod
    def _fernet(cls, v: str) -> str:
        try:
            Fernet(v.encode())
        except Exception as exc:  # noqa: BLE001 - 形式違いはすべて起動失敗にする
            raise ValueError("FERNET_KEY が Fernet の鍵の形式ではありません") from exc
        return v

    @model_validator(mode="after")
    def _safety(self) -> "Settings":
        if self.prod_spreadsheet_id != PROD_SPREADSHEET_ID_FIXED:
            raise ValueError("PROD_SPREADSHEET_ID が本番スプレッドシート（社長予定表）の ID と違います")
        if self.gcal_calendar_id != GCAL_CALENDAR_ID_FIXED:
            raise ValueError("GCAL_CALENDAR_ID が社長のカレンダーと違います")
        if not self.bootstrap_admin_list:
            raise ValueError("BOOTSTRAP_ADMINS が空です")
        for email in self.bootstrap_admin_list:
            if not _EMAIL_RE.match(email):
                raise ValueError("BOOTSTRAP_ADMINS にメールアドレスでない値があります")
            if not email.endswith("@" + self.allowed_domain):
                raise ValueError("BOOTSTRAP_ADMINS は社内ドメインのアドレスにしてください")
        if not self.delegate_email.endswith("@" + self.allowed_domain):
            raise ValueError("DELEGATE_EMAIL は社内ドメインのアドレスにしてください")

        if self.app_env == "staging":
            if not self.staging_spreadsheet_id:
                raise ValueError("ステージングに必要な値がありません: STAGING_SPREADSHEET_ID")
            if self.staging_spreadsheet_id in PRODUCTION_IDS:
                raise ValueError("STAGING_SPREADSHEET_ID が本番の ID を指しています")
        else:
            if self.staging_spreadsheet_id and self.staging_spreadsheet_id in PRODUCTION_IDS:
                raise ValueError("STAGING_SPREADSHEET_ID が本番の ID を指しています")
        return self

    @property
    def bootstrap_admin_list(self) -> list[str]:
        return split_emails(self.bootstrap_admins)

    @property
    def is_staging(self) -> bool:
        return self.app_env == "staging"

    @property
    def sheets_enabled(self) -> bool:
        """この環境のシートを読み書きしてよいか（staging で STAGING_SPREADSHEET_ID が仮の値なら False）。"""
        return not (self.is_staging and self.staging_spreadsheet_id == STAGING_SPREADSHEET_ID_PLACEHOLDER)

    @property
    def db_spreadsheet_id(self) -> str:
        """この環境のスプレッドシート（読む・行単位で書く先）。"""
        return self.staging_spreadsheet_id if self.is_staging else self.prod_spreadsheet_id

    @property
    def oauth_redirect_uri(self) -> str:
        return self.public_origin + "/auth/callback"

    @property
    def delegate_redirect_uri(self) -> str:
        return self.public_origin + "/auth/google-delegate/callback"

    @property
    def db_sheet_tz(self) -> ZoneInfo:
        """シートの値の読み書きに使う時間帯（壁時計）。照合用の db_sheet_timezone とは別。"""
        return ZoneInfo(self.sheet_wall_timezone)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
