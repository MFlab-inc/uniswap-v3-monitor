# -*- coding: utf-8 -*-
"""collect.py と tools/fetch_lp_extra.py を、模擬RPC（tests/mockrpc.py）に対して動かして確かめる。

    python tests/run_tests.py        # リポジトリ直下で実行。実際のRPC・APIキーは使わない

一時フォルダにコピーして動かすので、data/ や config.json は書き換えない。
確かめていないこと: 実際のRPC事業者の応答（回数制限の出方、古いブロックの読める範囲）、
GitHub Actions 上での動作、ダッシュボード（index.html）の表示。"""
import csv, json, os, shutil, subprocess, sys, tempfile, time, urllib.request
from datetime import date, datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import mockrpc as M

_UP = os.path.dirname(HERE)                      # リポジトリ直下（tests/ の1つ上）
PATCH = os.path.join(_UP, "patch") if os.path.exists(os.path.join(_UP, "patch", "collect.py")) else _UP
PORT = 18545
URL = f"http://127.0.0.1:{PORT}"
COLS = ["date", "timestamp", "block", "pool", "pair", "asset_class", "feeTier", "base_is_token0", "dec0", "dec1",
        "price", "tick", "sqrtPriceX96", "liquidity", "feeGrowthGlobal0X128", "feeGrowthGlobal1X128"]
TODAY = datetime.now(timezone.utc).date()
results = []


def ok(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    print(("  ○ " if cond else "  × ") + name + (f"  [{detail}]" if detail and not cond else ""))


def midnight(d): return int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp())
def D(s): return date.fromisoformat(s)
def days(a, b): return [a + timedelta(days=i) for i in range((b - a).days + 1)]


def row(chain, pool, d, blk):
    p = M.POOLS[(chain, pool)]
    sq, tick, liq, fg0, fg1 = M.state(chain, pool, blk)
    d0, d1 = M.TOKENS[(chain, p["t0"])][0], M.TOKENS[(chain, p["t1"])][0]
    base0 = M.TOKENS[(chain, p["t0"])][1] == "WETH"
    pr = (sq / M.Q96) ** 2 * 10 ** (d0 - d1)
    return {"date": d.isoformat(), "timestamp": midnight(d), "block": blk, "pool": pool, "pair": "ETH/USDC",
            "asset_class": "eth", "feeTier": p["fee"], "base_is_token0": base0, "dec0": d0, "dec1": d1,
            "price": round(pr if base0 else 1 / pr, 6), "tick": tick, "sqrtPriceX96": sq, "liquidity": liq,
            "feeGrowthGlobal0X128": fg0, "feeGrowthGlobal1X128": fg1}


def write(path, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLS, lineterminator="\n"); w.writeheader(); w.writerows(rows)


def read(path):
    with open(path, encoding="utf-8") as f:
        return list(csv.DictReader(f))


def fixture(chain, pool, other, start):
    """9月以降の実データと同じ崩れ方（欠け・収集時刻のずれ・別プールの混入）を持つCSVを作る"""
    c, rows = M.CHAINS[chain], []
    for d in days(start, TODAY - timedelta(days=1)):
        s = d.isoformat()
        if "2026-09-06" <= s <= "2026-09-10" or s == "2026-12-03":
            continue                                             # 欠けた日
        if s < "2026-09-06":
            rows.append(row(chain, pool, d, c.block_at(midnight(d))))        # backfill で取った行
        else:
            off = 3600 * (3 + (d.toordinal() * 7) % 9)                        # 実行時刻のずれ（3〜11時間）
            use = other if (other and s >= "2026-09-21" and d.toordinal() % 5 != 0) else pool
            rows.append(row(chain, use, d, c.block_at(midnight(d) + off)))
    return rows


def run(cmd, cwd, env_extra, timeout=600):
    env = dict(os.environ); env.update(env_extra)
    env.update({"NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
                "LPX_BACKOFF": "0.002", "LPX_PAUSE": "0", "PYTHONIOENCODING": "utf-8"})
    for k in ("RPC_ETHEREUM", "RPC_OPTIMISM", "RPC_BASE", "RPC_ARBITRUM", "RPC_BSC", "RPC_UNICHAIN"):
        if k not in env_extra: env.pop(k, None)
    r = subprocess.run([sys.executable, "-I"] + cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout + r.stderr


def stats(reset=False):
    return json.loads(urllib.request.urlopen(urllib.request.Request(URL + ("/reset" if reset else "/stats")), timeout=10).read())


def check_series(name, chain, pool, rows, start, frm):
    c = M.CHAINS[chain]
    ds = [r["date"] for r in rows]
    ok(f"{name}: {start}〜今日まで1日も欠けていない", ds == [d.isoformat() for d in days(start, TODAY)], f"{len(ds)}行 末尾{ds[-1]}")
    ok(f"{name}: 全行が固定先のプール", all(r["pool"].lower() == pool for r in rows))
    bad_blk = bad_val = 0
    for r in rows:
        if r["date"] < frm: continue
        d, blk = D(r["date"]), int(r["block"])
        diff = midnight(d) - c.ts(blk)
        if not (-1 <= diff < max(2, c.sec)): bad_blk += 1
        t = row(chain, pool, d, blk)
        if any(str(t[k]) != r[k] for k in ("sqrtPriceX96", "liquidity", "feeGrowthGlobal0X128", "feeGrowthGlobal1X128", "tick", "feeTier", "dec0", "dec1", "base_is_token0")) \
                or abs(float(r["price"]) - t["price"]) > 1e-6 * t["price"]:
            bad_val += 1
    ok(f"{name}: {frm}以降は全行が 00:00 UTC のブロック", bad_blk == 0, f"ずれ{bad_blk}行")
    ok(f"{name}: 値が模擬チェーンの正解と一致", bad_val == 0, f"不一致{bad_val}行")


def main():
    srv = subprocess.Popen([sys.executable, "-I", os.path.join(HERE, "mockrpc.py"), str(PORT)])
    try:
        for _ in range(50):
            try: stats(reset=True); break
            except Exception: time.sleep(0.1)
        T = tempfile.mkdtemp(prefix="uv3test_")
        shutil.copy(os.path.join(PATCH, "collect.py"), T); shutil.copy(os.path.join(PATCH, "config.json"), T)
        os.makedirs(os.path.join(T, "tools")); shutil.copy(os.path.join(PATCH, "tools", "fetch_lp_extra.py"), os.path.join(T, "tools"))
        os.makedirs(os.path.join(T, "data"))
        E, B = os.path.join(T, "data", "ethereum.csv"), os.path.join(T, "data", "base.csv")
        ES, BS = D("2026-08-01"), D("2024-08-01")
        fe, fb = fixture("ethereum", M.E5, M.E30, ES), fixture("base", M.B30, None, BS)
        write(E, fe); write(B, fb)
        n_mixed = sum(1 for r in fe if r["pool"] == M.E30)
        print(f"準備: ethereum {len(fe)}行（うち別プール {n_mixed}行）／ base {len(fb)}行。どちらも 9/6〜9/10・12/3 が欠け、9/11以降は収集時刻がずれている")
        RPCS = {"RPC_ETHEREUM": URL + "/ethereum/ok", "RPC_BASE": URL + "/base/ok"}
        old_e = {r["date"]: r for r in read(E)}

        print("\n【1】取り直し  collect.py --refetch-from 2026-09-06")
        rc, out = run(["collect.py", "--refetch-from", "2026-09-06"], T, RPCS)
        ok("正常終了", rc == 0, out[-400:])
        ok("別プールの行があることを知らせる", "固定先と違うプールの行" in out)
        re_, rb = read(E), read(B)
        check_series("ethereum", "ethereum", M.E5, re_, ES, "2026-09-06")
        check_series("base", "base", M.B30, rb, BS, "2026-09-06")
        ok("9/6より前の行は書き換えていない", all(old_e[r["date"]] == r for r in re_ if r["date"] < "2026-09-06"))
        ok("設定のない他チェーンはスキップして続行", "RPC_OPTIMISM が未設定" in out and "RPC_BSC が未設定" in out)

        print("\n【2】日次収集  collect.py（前日・当日の行を消してから実行）")
        for p in (E, B):
            write(p, [r for r in read(p) if r["date"] < (TODAY - timedelta(days=1)).isoformat()])
        rc, out = run(["collect.py"], T, RPCS)
        ok("正常終了", rc == 0, out[-400:])
        check_series("ethereum（欠けた前日も自動で埋まる）", "ethereum", M.E5, read(E), ES, "2026-09-06")
        check_series("base（欠けた前日も自動で埋まる）", "base", M.B30, read(B), BS, "2026-09-06")
        before = (open(E).read(), open(B).read()); stats(reset=True)
        rc, out = run(["collect.py"], T, RPCS)
        s = stats()
        ok("もう一度実行しても何も変わらない", (open(E).read(), open(B).read()) == before and "+0件" in out)
        ok("取得済みなら過去ブロックを読みに行かない", s["by_method"].get("eth_getBlockByNumber", 0) == 0, str(s["by_method"]))

        print("\n【3】引数の扱い")
        rc, out = run(["collect.py", "etherium"], T, RPCS); ok("チェーン名の打ち間違いは止まる", rc == 2 and "不明な引数" in out, out[-200:])
        rc, out = run(["collect.py", "--refetch-from", "2026/09/06"], T, RPCS); ok("日付の形式違いは止まる", rc != 0)
        rc, out = run(["collect.py", "--backfill", "5", "--refetch-from", "2026-09-06"], T, RPCS); ok("両方の指定は止まる", rc == 2)
        d_from, d_to = (TODAY - timedelta(days=22)).isoformat(), (TODAY - timedelta(days=20)).isoformat()   # --backfill 30 の範囲内
        write(B, [r for r in read(B) if not (d_from <= r["date"] <= d_to)])
        rc, out = run(["collect.py", "--backfill", "30", "base"], T, RPCS)
        ok("従来の --backfill も動く（base のみ・3日分を補充）", rc == 0 and "[base] +3件" in out and "[ethereum]" not in out, out[-300:])
        check_series("base（--backfill 後）", "base", M.B30, read(B), BS, "2026-09-06")
        # 期間外に別プールの行が残る場合の知らせ
        rows = read(E); rows[3] = {k: str(v) for k, v in row("ethereum", M.E30, D(rows[3]["date"]), int(rows[3]["block"])).items()}; write(E, rows)
        rc, out = run(["collect.py"], T, RPCS)
        ok("期間外に残る別プールの行は、消さずに直し方を知らせる", f"--refetch-from {rows[3]['date']} ethereum" in out and read(E)[3]["pool"] == M.E30, out[-300:])
        rc, out = run(["collect.py", "--refetch-from", rows[3]["date"], "ethereum"], T, RPCS)
        check_series("ethereum（知らせどおりに実行後）", "ethereum", M.E5, read(E), ES, rows[3]["date"])

        print("\n【4】プールを固定していないチェーンは従来どおり")
        cfg = json.load(open(os.path.join(T, "config.json"), encoding="utf-8"))
        ok("変更後の設定: 6チェーンすべてに pool がある", all(c.get("pool") for c in cfg["chains"].values()))
        del cfg["chains"]["optimism"]["pool"]
        T2 = tempfile.mkdtemp(prefix="uv3test_unpinned_"); shutil.copy(os.path.join(T, "collect.py"), T2); os.makedirs(os.path.join(T2, "data"))
        json.dump(cfg, open(os.path.join(T2, "config.json"), "w", encoding="utf-8"), ensure_ascii=False)
        O = os.path.join(T2, "data", "optimism.csv")
        oc = M.CHAINS["optimism"]
        write(O, [row("optimism", M.O5, d, oc.block_at(midnight(d))) for d in days(TODAY - timedelta(days=10), TODAY - timedelta(days=3))])
        rc, out = run(["collect.py", "optimism"], T2, {"RPC_OPTIMISM": URL + "/optimism/ok"})
        ro = read(O)
        ok("流動性が最大のプールを選ぶ（0.30%）", rc == 0 and ro[-1]["pool"] == M.O30 and ro[-1]["date"] == TODAY.isoformat(), out[-300:])
        ok("以前の行（別プール）は書き換えず、警告を出す", all(r["pool"] == M.O5 for r in ro[:8]) and "プールが変わりました" in out)

        print("\n【5】ETH/BTC の取得  tools/fetch_lp_extra.py（初回）")
        X = os.path.join(T, "data", "extra")
        stats(reset=True); t0 = time.time()
        rc, out = run(["tools/fetch_lp_extra.py"], T, RPCS)
        s = stats(); el = time.time() - t0
        ok("正常終了", rc == 0, out[-600:])
        cal_b = {r["date"]: int(r["block"]) for r in read(B)}; cal_e = {r["date"]: int(r["block"]) for r in read(E)}
        spec = [("base", "cbbtc", 500, M.XB5, cal_b, "2024-09-13"), ("base", "cbbtc", 3000, M.XB30, cal_b, "2024-09-14"),
                ("ethereum", "wbtc", 500, M.XE5, cal_e, ES.isoformat()), ("ethereum", "wbtc", 3000, M.XE30, cal_e, ES.isoformat())]

        def check_extra(tag):
            for chain, nm, fee, pool, cal, first in spec:
                path = os.path.join(X, f"ethbtc_{chain}_{nm}_{fee}.csv")
                if not os.path.exists(path): ok(f"{tag}{chain} {fee/10000:.2f}%: ファイルがある", False); continue
                rows = read(path); want = sorted(d for d in cal if d >= first)
                p = M.POOLS[(chain, pool)]; eth0 = M.TOKENS[(chain, p["t0"])][1] == "WETH"
                d0, d1 = M.TOKENS[(chain, p["t0"])][0], M.TOKENS[(chain, p["t1"])][0]
                bad = 0
                for r in rows:
                    st = M.state(chain, pool, int(r["block"]))
                    pr = (st[0] / M.Q96) ** 2 * 10 ** (d0 - d1); bpe = pr if eth0 else 1 / pr
                    if int(r["block"]) != cal[r["date"]] or (int(r["sqrtPriceX96"]), int(r["tick"]), int(r["liquidity"]), int(r["feeGrowthGlobal0X128"]), int(r["feeGrowthGlobal1X128"])) != st \
                            or r["pool"] != pool or int(r["feeTier"]) != fee or r["eth_is_token0"] != str(eth0) or abs(float(r["btc_per_eth"]) - bpe) > 1e-8 * bpe \
                            or not (0.02 < float(r["btc_per_eth"]) < 0.05):
                        bad += 1
                ok(f"{tag}{chain} {fee/10000:.2f}%: {first}〜の全日がそろい、値が正解と一致（{len(rows)}日）", [r["date"] for r in rows] == want and bad == 0, f"行{len(rows)}/想定{len(want)} 不一致{bad}")
        check_extra("")
        pj = {e["file"]: e for e in json.load(open(os.path.join(X, "pools.json"), encoding="utf-8"))}
        ok("9月の実データとの照合: Base 0.30% は5点一致、0.05% は0点", pj["ethbtc_base_cbbtc_3000.csv"]["matches_2026_09_dataset"] == "5/5" and pj["ethbtc_base_cbbtc_500.csv"]["matches_2026_09_dataset"] == "0/5", str({k: v["matches_2026_09_dataset"] for k, v in pj.items()}))
        ok("Ethereum 側は照合対象なし（null）", pj["ethbtc_ethereum_wbtc_500.csv"]["matches_2026_09_dataset"] is None)
        ok("ブロック探索をしない（過去ブロックの時刻を読みに行かない）", "eth_getBlockByNumber" not in s["by_method"] and "eth_blockNumber" not in s["by_method"], str(s["by_method"]))
        print(f"     通信 {s['http']}回 / RPC {s['calls']}件 / {el:.1f}秒（模擬）")
        golden = {f: open(os.path.join(X, f)).read() for f in os.listdir(X)}

        print("\n【6】もう一度実行（毎日の実行を想定）")
        stats(reset=True); rc, out = run(["tools/fetch_lp_extra.py"], T, RPCS); s = stats()
        ok("何も変わらない", {f: open(os.path.join(X, f)).read() for f in os.listdir(X)} == golden and "+0日" in out)
        print(f"     通信 {s['http']}回 / RPC {s['calls']}件")

        print("\n【7】途中で止まっても続きから取れる")
        shutil.rmtree(X); stats(reset=True)
        rc, out = run(["tools/fetch_lp_extra.py"], T, {"RPC_ETHEREUM": URL + "/ethereum/limit60", "RPC_BASE": URL + "/base/limit300"})
        part = {f: len(read(os.path.join(X, f))) for f in os.listdir(X) if f.endswith(".csv")}
        ok("止まっても異常終了せず、取れた分を保存", rc == 0 and part and "中断" in out, f"{part} {out[-300:]}")
        print(f"     途中保存: {part}")
        rc, out = run(["tools/fetch_lp_extra.py"], T, RPCS)
        ok("再実行で初回と完全に同じ結果になる", {f: open(os.path.join(X, f)).read() for f in os.listdir(X)} == golden)

        print("\n【8】まとめ送りに対応していないRPC・回数制限が出るRPC")
        shutil.rmtree(X); rc, out = run(["tools/fetch_lp_extra.py"], T, {"RPC_ETHEREUM": URL + "/ethereum/nobatch", "RPC_BASE": URL + "/base/nobatch"})
        ok("まとめ送り非対応でも同じ結果", rc == 0 and {f: open(os.path.join(X, f)).read() for f in os.listdir(X)} == golden, out[-300:])
        shutil.rmtree(X); rc, out = run(["tools/fetch_lp_extra.py"], T, {"RPC_ETHEREUM": URL + "/ethereum/flaky", "RPC_BASE": URL + "/base/flaky"})
        ok("429・502が3割混ざっても同じ結果", rc == 0 and {f: open(os.path.join(X, f)).read() for f in os.listdir(X)} == golden, out[-300:])

        print("\n【9】collect.py 側で取り直された日・消えた日への追従")
        rows = read(B); i = len(rows) - 40
        nb = int(rows[i]["block"]) - 7; rows[i] = {k: str(v) for k, v in row("base", M.B30, D(rows[i]["date"]), nb).items()}
        gone = rows[len(rows) - 20]["date"]; del rows[len(rows) - 20]; write(B, rows)
        stats(reset=True); rc, out = run(["tools/fetch_lp_extra.py"], T, RPCS); s = stats()
        cal_b.clear(); cal_b.update({r["date"]: int(r["block"]) for r in read(B)})
        check_extra("追従後 ")
        x = {r["date"]: r for r in read(os.path.join(X, "ethbtc_base_cbbtc_3000.csv"))}
        ok("ブロックが変わった日だけ取り直し、消えた日の行は残さない", int(x[rows[i]["date"]]["block"]) == nb and gone not in x and "+1日" in out, out[-300:])

        print("\n【10】RPCの設定がない・data が無い場合")
        rc, out = run(["tools/fetch_lp_extra.py"], T, {})
        ok("未設定ならスキップして正常終了", rc == 0 and out.count("未設定。スキップ") == 2)
        T3 = tempfile.mkdtemp(prefix="uv3test_empty_"); os.makedirs(os.path.join(T3, "tools")); shutil.copy(os.path.join(PATCH, "tools", "fetch_lp_extra.py"), os.path.join(T3, "tools"))
        rc, out = run(["tools/fetch_lp_extra.py"], T3, RPCS)
        ok("data/<chain>.csv が無ければスキップして正常終了", rc == 0 and "先に collect.py" in out, out[-300:])
        eth_before = {f: open(os.path.join(X, f)).read() for f in os.listdir(X) if "ethereum" in f}
        rc, out = run(["tools/fetch_lp_extra.py"], T, {"RPC_ETHEREUM": URL + "/base/ok"})
        ok("チェーンの取り違え（Ethereum用にBaseのURL）は、書き込まずに止まる", rc == 0 and "RPC のチェーンが違います（chainId=8453、想定=1）" in out and not os.path.exists(os.path.join(T, "data", "extra", "WRONG")) and {f: open(os.path.join(X, f)).read() for f in os.listdir(X) if "ethereum" in f} == eth_before, out[-300:])

        print("\n【11】7日分の取りこぼしの補充と、欠測の検査  tools/check_gaps.py")
        shutil.copy(os.path.join(PATCH, "tools", "check_gaps.py"), os.path.join(T, "tools"))
        shutil.rmtree(X, ignore_errors=True)
        rc, out = run(["collect.py", "--refetch-from", gone], T, RPCS)      # 【9】で消した日を戻す
        full = [r["date"] for r in read(B)]
        write(B, [r for r in read(B) if r["date"] < (TODAY - timedelta(days=6)).isoformat()])
        rc, out = run(["tools/check_gaps.py"], T, {})
        ok("抜けがあれば終了コード1で日付を示す", rc == 1 and "base.csv: 欠測 7日" in out and TODAY.isoformat() in out, out[-300:])
        rc, out = run(["collect.py", "base"], T, RPCS)
        ok("直近7日分の抜けは1回の実行で埋まる", rc == 0 and [r["date"] for r in read(B)] == full, out[-300:])
        rc, out = run(["tools/check_gaps.py"], T, {})
        ok("抜けがなければ終了コード0", rc == 0 and "欠測なし" in out, out[-300:])
    finally:
        srv.terminate()
    n_ok = sum(1 for _, c, _ in results if c)
    print(f"\n結果: {n_ok}/{len(results)} 合格")
    sys.exit(0 if n_ok == len(results) else 1)


if __name__ == "__main__":
    main()
