# -*- coding: utf-8 -*-
"""data/*.csv と data/extra/*.csv の日付に抜けがないかを確かめる。

    python tools/check_gaps.py              # 今日（UTC）まで
    python tools/check_gaps.py 2027-01-01   # 指定した日まで

直近 DAYS 日に抜けがあれば一覧を表示して終了コード 1 で終わる。collect.yml の最後
（commit の後）で実行するので、抜けがあると実行が失敗扱いになる。データの保存には影響しない。
ファイルの最初の日より前は抜けと数えない。
"""
import csv, glob, sys
from datetime import date, datetime, timedelta, timezone

DAYS = 30


def main(argv):
    end = date.fromisoformat(argv[0]) if argv else datetime.now(timezone.utc).date()
    paths = sorted(glob.glob("data/*.csv") + glob.glob("data/extra/*.csv"))
    if not paths:
        print("::error::data/ に CSV がありません")
        return 1
    bad = 0
    for path in paths:
        with open(path, encoding="utf-8") as f:
            have = {r["date"] for r in csv.DictReader(f)}
        start = end - timedelta(days=DAYS - 1)
        if have:
            start = max(start, date.fromisoformat(min(have)))
        want = (start + timedelta(days=i) for i in range((end - start).days + 1))
        miss = [d.isoformat() for d in want if d.isoformat() not in have]
        if miss:
            bad += 1
            print(f"::error::{path}: 欠測 {len(miss)}日 {' '.join(miss)}")
    if bad:
        print("直し方: Actions → collect → Run workflow の refetch_from に、いちばん古い欠測日を入れて実行する")
        print("収集をやめたチェーンの場合は、その CSV を data/ の外へ移す（取り直しでは直らない）")
        return 1
    print(f"欠測なし（{len(paths)}ファイル、{end.isoformat()} まで直近{DAYS}日）")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
