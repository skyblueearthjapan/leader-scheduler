"""社長スケジュール 画面の見本サーバー（テスト用。本番では使わない）

../static の 3 つのファイルを配り、/api/config と /api/rpc/<関数名> に固定の JSON を返す。
戻り値の形は GAS 版（gas/Code.gs）と同じ。標準ライブラリだけで動く。

使い方:
    python vps-app/web/dev/mock_server.py [port]      # 既定 8765
    http://127.0.0.1:8765/ を開く

試験用の口:
    GET /__calls                  受けた RPC の記録（JSON）
    GET /__fail?status=401&count=1  次の count 回の RPC を status で失敗させる（401 でログイン切れ）
    GET /auth/login?next=...      ログイン画面の代わり（next へ戻るリンクを出す）
"""

import json
import sys
from datetime import date, timedelta
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

CALLS = []
FAIL = {"status": 0, "count": 0}

# nginx と同じ CSP（インラインの script と on 属性を禁止）
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
    "font-src https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self'; frame-ancestors 'self'"
)


def month_start(d):
    return d.replace(day=1)


def add_months(d, n):
    y, m = d.year, d.month - 1 + n
    return date(y + m // 12, m % 12 + 1, 1)


TODAY = date.today()
BASE = month_start(TODAY)
NEXT = add_months(BASE, 1)
RANGE_TO = add_months(BASE, 2) - timedelta(days=1)


def iso(d):
    return d.isoformat()


def ev(eid, d, start="", end="", all_day=False, title="", typ="", location="", memo="", end_date=None,
       board_title=""):
    return {
        "gcal_event_id": eid,
        "event_id": eid,
        "date": iso(d),
        "end_date": iso(end_date or d),
        "start_time": start,
        "end_time": end,
        "is_all_day": all_day,
        "title": board_title or title,
        "location": location,
        "memo": memo,
        "gcal_title": title,
        "gcal_location": location,
        "gcal_description": memo,
        "board_title": board_title,
        "board_location": "",
        "board_memo": "",
        "type": typ,
        "display_order": 0,
        "pin": False,
        "gcal_status": "confirmed",
        "board_updated_at": "",
    }


EVENTS = [
    # 単日・時刻あり
    ev("e1", BASE + timedelta(days=2), "10:00", "11:00", title="役員会議", typ="MEET", location="本社3F"),
    # 複数日の終日（3 日間）
    ev("e2", BASE + timedelta(days=4), all_day=True, title="東京出張", typ="OUT",
       end_date=BASE + timedelta(days=6)),
    # 日をまたぐ時刻あり
    ev("e3", BASE + timedelta(days=9), "22:00", "01:00", title="夜間対応", typ="OTHER",
       end_date=BASE + timedelta(days=10)),
    # マスタに無い種別（既定の色・コードそのものを名前に）
    ev("e4", BASE + timedelta(days=12), "15:00", "16:00", title="打合せ", typ="MEETING"),
    # 種別が空
    ev("e5", BASE + timedelta(days=12), "09:00", "", title="来客", typ=""),
    # 月をまたぐ終日（今月末〜来月 2 日）
    ev("e6", NEXT - timedelta(days=1), all_day=True, title="展示会", typ="VISIT",
       end_date=NEXT + timedelta(days=1)),
    # 件名の上書きあり
    ev("e7", NEXT + timedelta(days=9), "13:00", "14:00", title="元の件名", typ="VIP",
       board_title="上書きした件名", memo="説明文"),
]


def bootstrap():
    return {
        "ok": True,
        "user": {"email": "tester@lineworks-local.info", "role": "admin"},
        "settings": {"tz": "Asia/Tokyo", "baseMonth": BASE.strftime("%Y-%m"), "editableMonths": 2},
        "masters": {
            "types": [
                {"code": "OUT", "label": "外出", "color": "#10b981", "sort": 1},
                {"code": "VIP", "label": "来客VIP", "color": "#f59e0b", "sort": 2},
                {"code": "VISIT", "label": "訪問", "color": "#f97316", "sort": 3},
                {"code": "MEET", "label": "会議", "color": "#7c3aed", "sort": 4},
                {"code": "DINNER", "label": "会食", "color": "#ec4899", "sort": 5},
                {"code": "OTHER", "label": "その他", "color": "#64748b", "sort": 6},
            ],
            "statuses": [{"code": "confirmed", "label": "確定", "sort": 1}],
        },
        "range": {"fromISO": iso(BASE), "toISO": iso(RANGE_TO)},
        "events": EVENTS,
        "notes": {BASE.strftime("%Y-%m"): "今月の備考"},
        "daySettings": {iso(BASE + timedelta(days=1)): "HOLIDAY"},
        "syncStatus": {"enabled": True, "lastSyncAt": "2026-12-03T11:15:44Z", "calendarId": "cal@example"},
        "notesUpdatedAt": {BASE.strftime("%Y-%m"): "2026-12-01T00:00:00.000Z"},
        "daySettingsUpdatedAt": {iso(BASE + timedelta(days=1)): "2026-12-01T00:00:00.000Z"},
    }


def rpc(method, args):
    if method == "getBootstrap":
        return bootstrap()
    if method == "saveBoardOverride":
        return {"ok": True, "gcal_event_id": (args[0] or {}).get("gcal_event_id")}
    if method == "upsertNote":
        return {"ok": True}
    if method == "setDaySetting":
        return {"ok": True, "action": "removed" if not args[1] else "updated"}
    if method == "manualSyncNow":
        return {"ok": True, "created": 1, "updated": 2}
    if method == "listArchive":
        mk = args[0] if args else ""
        return {
            "ok": True,
            "events": [
                {"date": mk + "-03", "start_time": "10:00", "end_time": "11:00", "is_all_day": False,
                 "type": "MEET", "title": "過去の会議", "location": "本社", "memo": ""},
                {"date": mk + "-10", "start_time": "", "end_time": "", "is_all_day": True,
                 "type": "MEETING", "title": "過去の終日", "location": "", "memo": "", "is_deleted": True},
            ],
        }
    return None


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(STATIC_DIR), **kw)

    def end_headers(self):
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def _json(self, status, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/api/config":
            return self._json(200, {"portalUrl": "https://portal.example/"})
        if u.path == "/__calls":
            return self._json(200, CALLS)
        if u.path == "/__fail":
            q = parse_qs(u.query)
            FAIL["status"] = int(q.get("status", ["500"])[0])
            FAIL["count"] = int(q.get("count", ["1"])[0])
            return self._json(200, FAIL)
        if u.path == "/auth/login":
            nxt = parse_qs(u.query).get("next", ["/"])[0]
            body = f'<!doctype html><meta charset="utf-8"><p>ログイン画面（見本）</p><a href="{nxt}">戻る</a>'
            data = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        return super().do_GET()

    def do_POST(self):
        u = urlparse(self.path)
        if not u.path.startswith("/api/rpc/"):
            return self._json(404, {"ok": False, "error": "NOT_FOUND"})
        method = u.path[len("/api/rpc/"):]
        length = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self._json(400, {"ok": False, "error": "BAD_JSON"})
        args = payload.get("args", [])
        CALLS.append({"method": method, "args": args})
        if FAIL["count"] > 0:
            FAIL["count"] -= 1
            return self._json(FAIL["status"], {"ok": False, "error": "見本の失敗（%d）" % FAIL["status"]})
        res = rpc(method, args)
        if res is None:
            return self._json(404, {"ok": False, "error": "UNKNOWN_METHOD: " + method})
        return self._json(200, res)


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"mock server: http://127.0.0.1:{port}/  (static: {STATIC_DIR})")
    srv.serve_forever()


if __name__ == "__main__":
    main()
