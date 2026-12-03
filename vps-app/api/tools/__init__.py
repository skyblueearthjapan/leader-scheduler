"""運用の道具の置き場（担当 D: 移行・照合・切り替えの道具）。worker のコンテナで `python -m tools.<名前>` で動かす。

リクエストの外で動くので、委任は google_delegate.get_access_token()、DB は app.db.SessionLocal を使う（罠 6）。
シートへ書く道具も safety と write_gate を必ず通す（SheetsApi を使えば通る）。
"""
