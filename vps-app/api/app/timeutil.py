"""時刻。サーバーの「今」はここだけで決める。

- 「今」は now_utc() だけ。「今日」は today_jst()。date.today・datetime.now・datetime.utcnow を
  app/ のほかの場所で使わない（tests/test_timeutil.py が grep で拒む）。
- 各モジュールは `from app import timeutil` として `timeutil.now_utc()` を呼ぶ
  （試験で `monkeypatch.setattr(timeutil, "now_utc", ...)` が効くように）。
- DB に入れる日時は UTC。画面へ返す JSON は GAS と同じ文字（JST の 'yyyy-MM-dd HH:mm:ss' か、JS の toISOString）。
- 基準月は常に今月（Asia/Tokyo）。GAS の getSettings_ と同じ（B5 は使わない）。
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

JST = ZoneInfo("Asia/Tokyo")
UTC = timezone.utc


def now_utc() -> datetime:
    """今（UTC、時差付き）。試験ではこの関数を差し替える。"""
    return datetime.now(UTC)


def now_jst() -> datetime:
    """今（日本時間）。now_utc() から求める（差し替えが効くように）。"""
    return now_utc().astimezone(JST)


def today_jst() -> date:
    """今日（日本時間の日付）。06:30 JST は UTC では前日の 21:30 だが、今日は JST の日付。"""
    return now_jst().date()


def to_jst(value: datetime) -> datetime:
    """時差付きの日時を日本時間に。時差のない値は UTC とみなす。"""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(JST)


def jst_datetime(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0) -> datetime:
    """日本時間の壁時計の日時（時差付き）。"""
    return datetime(year, month, day, hour, minute, second, tzinfo=JST)


def jst_midnight(d: date) -> datetime:
    """その日の 0 時（日本時間、時差付き）。"""
    return datetime(d.year, d.month, d.day, tzinfo=JST)


# GAS の Utilities.formatDate の書き方（yyyy・MM・dd・HH・mm・ss・M・d・H・SSS）
_PATTERN_TOKEN = re.compile(r"yyyy|yy|MM|M|dd|d|HH|H|mm|ss|SSS|'[^']*'")


def to_jst_text(value: datetime | date | None, pattern: str = "yyyy-MM-dd HH:mm:ss") -> str:
    """日時・日付を GAS の書き方（'yyyy-MM-dd'・'yyyy-MM-dd HH:mm'・'yyyy-MM-dd HH:mm:ss'・'M/d' など）で文字にする。

    datetime は日本時間に直してから書く（時差のない値は UTC とみなす）。date はそのまま。None は ''。
    """
    if value is None:
        return ""
    if isinstance(value, datetime):
        moment = to_jst(value)
        h, mi, s, ms = moment.hour, moment.minute, moment.second, moment.microsecond // 1000
        y, mo, d = moment.year, moment.month, moment.day
    else:
        y, mo, d = value.year, value.month, value.day
        h = mi = s = ms = 0

    def repl(m: re.Match[str]) -> str:
        tok = m.group(0)
        if tok.startswith("'"):
            return tok[1:-1]
        return {
            "yyyy": f"{y:04d}",
            "yy": f"{y % 100:02d}",
            "MM": f"{mo:02d}",
            "M": str(mo),
            "dd": f"{d:02d}",
            "d": str(d),
            "HH": f"{h:02d}",
            "H": str(h),
            "mm": f"{mi:02d}",
            "ss": f"{s:02d}",
            "SSS": f"{ms:03d}",
        }[tok]

    return _PATTERN_TOKEN.sub(repl, pattern)


def jst_date_of(value: datetime) -> date:
    """日時の日本時間の日付。"""
    return to_jst(value).date()


# ===== 月（基準月は常に今月。Asia/Tokyo） =====


def month_key(d: date | datetime) -> str:
    """'yyyy-MM'（datetime は JST の日付で）。"""
    day = jst_date_of(d) if isinstance(d, datetime) else d
    return f"{day.year:04d}-{day.month:02d}"


def base_month(now: datetime | None = None) -> str:
    """基準月（今月、JST）。"""
    return month_key(now or now_utc())


def add_months(month: str, n: int) -> str:
    """'yyyy-MM' に n か月足す（n は負でもよい）。"""
    y, m = (int(x) for x in month.split("-"))
    total = y * 12 + (m - 1) + n
    return f"{total // 12:04d}-{total % 12 + 1:02d}"


def month_first_day(month: str) -> date:
    y, m = (int(x) for x in month.split("-"))
    return date(y, m, 1)


def month_last_day(month: str) -> date:
    return month_first_day(add_months(month, 1)) - timedelta(days=1)


def iso_utc_z(value: datetime) -> str:
    """JS の Date.prototype.toISOString() と同じ形（'2026-12-03T11:15:44.123Z'）。gcal_last_sync_at に使う。"""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    v = value.astimezone(UTC)
    return v.strftime("%Y-%m-%dT%H:%M:%S.") + f"{v.microsecond // 1000:03d}Z"
