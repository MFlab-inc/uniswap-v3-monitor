# -*- coding: utf-8 -*-
"""
ETH/BTC プールの日次データ  ── tools/fetch_lp_extra.py
=========================================================
Uniswap V3 の ETH/BTC プール（Base: WETH/cbBTC、Ethereum: WBTC/WETH）から、
slot0 / liquidity / feeGrowthGlobal を1日1点ずつ読み、data/extra/ に保存する。

    python tools/fetch_lp_extra.py        # まだ取っていない日だけ取る（毎日実行してよい）

仕組み:
  - 日付とブロック番号は data/base.csv・data/ethereum.csv（collect.py の出力）の行をそのまま
    使う。同じ日の ETH/USDC と ETH/BTC を同じブロックで読むことになり、ブロック探索の RPC も
    要らない。このため collect.py の後に実行すること。
  - 手数料 0.05% と 0.30% のプールを、常に両方とも記録する。「流動性が大きい方」を毎回
    選び直すと、日によって記録先が入れ替わり、別プールの行が混ざるため。
  - RPC はアーカイブ対応が必要。URL は環境変数 RPC_BASE / RPC_ETHEREUM から読む。
    未設定のチェーンはスキップする（エラーにはしない）。
  - 途中で止まっても取得済み分は保存され、次回は続きから取る。
  - data/<chain>.csv の行のブロック番号が変わった日（collect.py --refetch-from で取り直した日）は、
    こちらも取り直して置き換える。

出力:
  data/extra/ethbtc_<chain>_<btc>_<fee>.csv
      date,timestamp,block,chain,pool,feeTier,eth_is_token0,dec0,dec1,btc_per_eth,tick,
      sqrtPriceX96,liquidity,feeGrowthGlobal0X128,feeGrowthGlobal1X128
      ※ btc_per_eth は「1 ETH あたりの BTC 枚数」。feeGrowthGlobal は10進文字列（桁落ちなし）。
  data/extra/pools.json
      記録しているプールの一覧（アドレス・トークン・件数・期間・過去データとの照合結果）
"""
import csv, json, os, sys, time, urllib.error, urllib.request

ROOT = os.environ.get("LPX_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
OUT = os.path.join(DATA, "extra")
BACKOFF = float(os.environ.get("LPX_BACKOFF", "1.5"))   # 再試行の待ち時間の基準（秒）
PAUSE = float(os.environ.get("LPX_PAUSE", "0.08"))      # リクエスト間の待ち時間（秒）
SAVE_EVERY = 200                                        # 何日分ごとに途中保存するか

Q96 = 2 ** 96
TIERS = (500, 3000)
SEL = {  # collect.py と同じ値
    "getPool": "0x1698ee82", "slot0": "0x3850c7bd", "liquidity": "0x1a686502",
    "fg0": "0xf3058399", "fg1": "0x46141319", "token0": "0x0dfe1681", "token1": "0xd21220a7",
    "fee": "0xddca3f43", "decimals": "0x313ce567", "symbol": "0x95d89b41",
}
TARGETS = {
    "base": {
        "rpc_env": "RPC_BASE", "calendar": "base.csv", "btc_name": "cbbtc", "chain_id": 8453,
        "factory": "0x33128a8fC17869897dcE68Ed026d694621f6FDfD",
        "weth": "0x4200000000000000000000000000000000000006",
        "btc": "0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf",
    },
    "ethereum": {
        "rpc_env": "RPC_ETHEREUM", "calendar": "ethereum.csv", "btc_name": "wbtc", "chain_id": 1,
        "factory": "0x1F98431c8aD98523631AE4a59f267346ea31F984",
        "weth": "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2",
        "btc": "0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599",
    },
}
COLS = ["date", "timestamp", "block", "chain", "pool", "feeTier", "eth_is_token0", "dec0", "dec1",
        "btc_per_eth", "tick", "sqrtPriceX96", "liquidity", "feeGrowthGlobal0X128", "feeGrowthGlobal1X128"]

# 照合用の目印。2026年9月に別の手順（fetch_ethbtc_pool.py）で取った Base WETH/cbBTC の
# 722日分から5点。同じブロックで読んだ値が完全に一致すれば、同じプールを同じ方法で
# 読めていることの確認になる。(date, block, sqrtPriceX96, liquidity, fg0, fg1)
ANCHORS = {
    "base": [
        ("2024-09-14", 19741327, 159109124414020579027742, 32869950617031332,
         1564984183630284567529587591172577065557, 5357584956629251556727416120),
        ("2025-03-13", 27517327, 119627446814137457364657, 19510998314994000,
         2532954534571135763609911826852533779744692, 8056253661657086471519546751920),
        ("2025-09-10", 35336527, 155752362180877370526383, 13027978864311171,
         5119195852778322509615852699921304801082226, 14855980174686224520638387621254),
        ("2026-03-08", 43069327, 135556692687823304469143, 91706225074272864,
         6916390841807681852500029298278065909510293, 20753098002448147316035391150414),
        ("2026-09-05", 50888527, 139079894616188682224047, 312579315724900327,
         7513239596417327201172868269199923079343137, 22494339672528911562910341815388),
    ],
}


def enc_a(a): return a.lower().replace("0x", "").rjust(64, "0")
def enc_u(n): return hex(n)[2:].rjust(64, "0")
def s256(h):
    v = int(h, 16)
    return v - 2 ** 256 if v >= 2 ** 255 else v


def rate_limited(err):
    """JSON-RPC のエラーが「呼び出し回数の制限」かどうか（HTTP 200 で返す事業者がある）"""
    if not isinstance(err, dict):
        return False
    msg = str(err.get("message", "")).lower()
    return err.get("code") in (429, -32005) or any(k in msg for k in ("rate", "exceeded", "capacity", "too many"))


class RPC:
    def __init__(self, url):
        self.url, self.n, self.batch_ok = url, 0, True

    def _post(self, payload):
        body = json.dumps(payload).encode()
        last = None
        for a in range(7):
            req = urllib.request.Request(self.url, data=body, headers={
                "Content-Type": "application/json", "User-Agent": "uv3-monitor"})
            wait = min(60.0, BACKOFF * 2 ** a)
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    return json.loads(r.read())
            except urllib.error.HTTPError as e:
                last = e
                if e.code not in (429, 500, 502, 503, 504):
                    raise RuntimeError(f"RPC が HTTP {e.code} を返しました") from None
                ra = e.headers.get("Retry-After") if e.headers else None
                if ra and ra.isdigit():
                    wait = max(wait, min(120.0, float(ra)))
            except Exception as e:           # 接続失敗・タイムアウト・JSONとして読めない応答
                last = e
            time.sleep(wait)
        raise RuntimeError(f"RPC が応答しません（{type(last).__name__}）")

    def call(self, method, params):
        for a in range(6):
            self.n += 1
            o = self._post({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
            if isinstance(o, dict) and "error" not in o and "result" in o:
                time.sleep(PAUSE)
                return o["result"]
            err = o.get("error") if isinstance(o, dict) else None
            if rate_limited(err):
                time.sleep(min(60.0, BACKOFF * 2 ** a))
                continue
            raise RuntimeError(f"RPC エラー: {err if err else '想定外の応答'}")
        raise RuntimeError("RPC の回数制限が続いています。時間をおいて再実行してください")

    def batch(self, calls):
        """calls: [(method, params), ...] をまとめて送り、同じ順序で結果を返す。
        まとめ送りに対応していない RPC では、1件ずつ送る方式に自動で切り替える。"""
        if not self.batch_ok or len(calls) == 1:
            return [self.call(m, p) for m, p in calls]
        for a in range(6):
            payload = [{"jsonrpc": "2.0", "id": i, "method": m, "params": p} for i, (m, p) in enumerate(calls)]
            self.n += len(calls)
            out = self._post(payload)
            if not isinstance(out, list):
                if isinstance(out, dict) and rate_limited(out.get("error")):
                    time.sleep(min(60.0, BACKOFF * 2 ** a))
                    continue
                self.batch_ok = False        # まとめ送り非対応
                return [self.call(m, p) for m, p in calls]
            by = {o.get("id"): o for o in out if isinstance(o, dict)}
            items = [by.get(i) for i in range(len(calls))]
            if any(it is None or rate_limited(it.get("error")) for it in items):
                time.sleep(min(60.0, BACKOFF * 2 ** a))
                continue
            bad = [it["error"] for it in items if "error" in it]
            if bad:
                raise RuntimeError(f"RPC エラー: {bad[0]}")
            time.sleep(PAUSE)
            return [it["result"] for it in items]
        raise RuntimeError("RPC の回数制限が続いています。時間をおいて再実行してください")

    def eth_call(self, to, data, blk="latest"):
        return self.call("eth_call", [{"to": to, "data": data}, hex(blk) if isinstance(blk, int) else blk])


def token_meta(rpc, addr):
    raw_dec = rpc.eth_call(addr, SEL["decimals"])
    if raw_dec in ("0x", ""):
        raise RuntimeError(f"トークン {addr} がこのチェーンに見つかりません")
    dec = int(raw_dec, 16)
    try:
        raw = rpc.eth_call(addr, SEL["symbol"])[2:]
        if len(raw) > 128:                   # 動的 string
            ln = int(raw[64:128], 16)
            sym = bytes.fromhex(raw[128:128 + ln * 2]).decode("utf-8", "replace")
        else:                                # bytes32 固定長
            sym = bytes.fromhex(raw).rstrip(b"\x00").decode("utf-8", "replace")
    except Exception:
        sym = "?"
    return dec, sym


def load_calendar(path):
    """data/<chain>.csv から (date, timestamp, block) を日付順に返す"""
    if not os.path.exists(path):
        return []
    cal = {}
    with open(path, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            try:
                cal[r["date"]] = (r["date"], int(r["timestamp"]), int(r["block"]))
            except (KeyError, ValueError):
                continue
    return [cal[d] for d in sorted(cal)]


def load_rows(path):
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        return {r["date"]: r for r in csv.DictReader(f)}


def save_rows(path, rows):
    tmp = path + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLS, lineterminator="\n")
        w.writeheader()
        for d in sorted(rows):
            w.writerow({k: rows[d][k] for k in COLS})
    os.replace(tmp, path)


def discover(rpc, chain, t):
    """factory から 0.05% / 0.30% のプールを引き、トークン構成を確かめる"""
    cid = int(rpc.call("eth_chainId", []), 16)
    if cid != t["chain_id"]:                 # 環境変数の入れ違い（例: RPC_ETHEREUM に Base のURL）に気付けるように
        raise RuntimeError(f"RPC のチェーンが違います（chainId={cid}、想定={t['chain_id']}）。{t['rpc_env']} の値を確認すること")
    wd, ws = token_meta(rpc, t["weth"])
    bd, bs = token_meta(rpc, t["btc"])
    # アドレスの取り違えに気付けるよう、桁数とシンボルを確かめる
    if wd != 18 or "ETH" not in ws.upper():
        raise RuntimeError(f"WETH の設定が想定と違います（symbol={ws}, decimals={wd}）")
    if bd != 8 or "BTC" not in bs.upper():
        raise RuntimeError(f"BTC 側トークンの設定が想定と違います（symbol={bs}, decimals={bd}）")
    pools = []
    for fee in TIERS:
        addr = "0x" + rpc.eth_call(t["factory"], SEL["getPool"] + enc_a(t["weth"]) + enc_a(t["btc"]) + enc_u(fee))[-40:]
        if int(addr, 16) == 0:
            print(f"  手数料 {fee/10000:.2f}%: プールなし")
            continue
        t0 = "0x" + rpc.eth_call(addr, SEL["token0"])[-40:]
        t1 = "0x" + rpc.eth_call(addr, SEL["token1"])[-40:]
        f_on = int(rpc.eth_call(addr, SEL["fee"]), 16)
        if {t0.lower(), t1.lower()} != {t["weth"].lower(), t["btc"].lower()} or f_on != fee:
            raise RuntimeError(f"プール {addr} の構成が想定と違います（token0={t0}, token1={t1}, fee={f_on}）")
        eth0 = t0.lower() == t["weth"].lower()
        pools.append({
            "chain": chain, "pool": addr, "fee": fee, "eth_is_token0": eth0,
            "token0": t0, "token1": t1, "sym0": ws if eth0 else bs, "sym1": bs if eth0 else ws,
            "dec0": wd if eth0 else bd, "dec1": bd if eth0 else wd,
            "file": f"ethbtc_{chain}_{t['btc_name']}_{fee}.csv",
        })
        print(f"  手数料 {fee/10000:.2f}%: {addr}  {pools[-1]['sym0']}/{pools[-1]['sym1']}")
    return pools


def is_live(rpc, pool, blk):
    """そのブロックの時点でプールが作られ、価格が設定されているか"""
    raw = rpc.eth_call(pool, SEL["slot0"], blk)[2:]
    return len(raw) >= 128 and int(raw[0:64], 16) != 0


def first_live_index(rpc, pool, cal):
    """プールが使える最初の日（cal の位置）。一度使えるようになれば以後は使えるので二分探索できる"""
    if not cal or not is_live(rpc, pool, cal[-1][2]):
        return None
    if is_live(rpc, pool, cal[0][2]):
        return 0
    lo, hi = 0, len(cal) - 1                 # lo: まだ使えない / hi: 使える
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if is_live(rpc, pool, cal[mid][2]):
            hi = mid
        else:
            lo = mid
    return hi


def make_row(p, d, ts, blk, res):
    s0, liq, fg0, fg1 = res
    raw = s0[2:]
    if len(raw) < 128:
        raise RuntimeError("slot0 が空（このブロックではプールが未作成）")
    sq = int(raw[0:64], 16)
    if sq == 0:
        raise RuntimeError("価格が未設定")
    ratio = (sq / Q96) ** 2 * (10 ** (p["dec0"] - p["dec1"]))      # token0 1枚あたりの token1 枚数
    btc_per_eth = ratio if p["eth_is_token0"] else 1 / ratio
    return {
        "date": d, "timestamp": ts, "block": blk, "chain": p["chain"], "pool": p["pool"],
        "feeTier": p["fee"], "eth_is_token0": p["eth_is_token0"], "dec0": p["dec0"], "dec1": p["dec1"],
        "btc_per_eth": f"{btc_per_eth:.10g}", "tick": s256(raw[64:128]), "sqrtPriceX96": sq,
        "liquidity": int(liq, 16), "feeGrowthGlobal0X128": int(fg0, 16), "feeGrowthGlobal1X128": int(fg1, 16),
    }


def check_anchors(chain, rows):
    """過去に別手順で取ったデータと、同じブロックの値が一致するかを数える。照合対象が無ければ None"""
    anchors = ANCHORS.get(chain)
    if not anchors:
        return None
    hit = 0
    for d, blk, sq, liq, fg0, fg1 in anchors:
        r = rows.get(d)
        if r and int(r["block"]) == blk and int(r["sqrtPriceX96"]) == sq and int(r["liquidity"]) == liq \
                and int(r["feeGrowthGlobal0X128"]) == fg0 and int(r["feeGrowthGlobal1X128"]) == fg1:
            hit += 1
    return f"{hit}/{len(anchors)}"


def run_chain(chain, t, rpc):
    cal = load_calendar(os.path.join(DATA, t["calendar"]))
    if not cal:
        print(f"[{chain}] data/{t['calendar']} が無いか空。先に collect.py を実行すること。スキップ")
        return []
    print(f"[{chain}] 日付とブロックの対応: {len(cal)}日分（{cal[0][0]} 〜 {cal[-1][0]}）")
    pools = discover(rpc, chain, t)
    if not pools:
        return []
    blk_of = {d: (ts, blk) for d, ts, blk in cal}

    need, store = {}, {}
    for p in pools:
        path = os.path.join(OUT, p["file"])
        rows = load_rows(path)
        # 対応表から消えた日付の行は残さない（collect.py 側で日付が作り直された場合の食い違い防止）
        rows = {d: r for d, r in rows.items() if d in blk_of}
        store[p["pool"]] = rows
        i0 = first_live_index(rpc, p["pool"], cal)
        if i0 is None:
            print(f"  手数料 {p['fee']/10000:.2f}%: 最新の時点でも未作成。スキップ")
            need[p["pool"]] = set()
            continue
        todo = set()
        for d, ts, blk in cal[i0:]:
            r = rows.get(d)
            if r is None or int(r["block"]) != blk or r["pool"].lower() != p["pool"].lower():
                todo.add(d)
        need[p["pool"]] = todo
        print(f"  手数料 {p['fee']/10000:.2f}%: 取得開始日 {cal[i0][0]} ／ 取得済み {len(rows)}日 ／ 今回取る日 {len(todo)}日")

    dates = sorted(set().union(*need.values())) if need else []
    done = fails = streak = 0

    def flush():
        for p in pools:
            if store[p["pool"]]:
                save_rows(os.path.join(OUT, p["file"]), store[p["pool"]])

    try:
        for d in dates:
            ts, blk = blk_of[d]
            tag = hex(blk)
            targets = [p for p in pools if d in need[p["pool"]]]
            calls = []
            for p in targets:
                for k in ("slot0", "liquidity", "fg0", "fg1"):
                    calls.append(("eth_call", [{"to": p["pool"], "data": SEL[k]}, tag]))
            try:
                res = rpc.batch(calls)
                for i, p in enumerate(targets):
                    store[p["pool"]][d] = make_row(p, d, ts, blk, res[i * 4:i * 4 + 4])
                done += 1
                streak = 0
                if done % 100 == 0:
                    print(f"  {d}  {done}/{len(dates)}日  (RPC {rpc.n}回)")
                if done % SAVE_EVERY == 0:
                    flush()
            except Exception as e:
                fails += 1
                streak += 1
                print(f"  ! {d}: {e}")
                if streak >= 20:
                    print(f"[{chain}] 失敗が20日続いたため中断。取得済み分を保存する")
                    break
    finally:
        flush()

    out = []
    for p in pools:
        rows = store[p["pool"]]
        ds = sorted(rows)
        match = check_anchors(chain, rows)
        if match is not None and ds:
            print(f"  手数料 {p['fee']/10000:.2f}%: 2026年9月のデータとの照合 {match} 点一致")
        out.append({
            "file": p["file"], "chain": chain, "pair": f"{p['sym0']}/{p['sym1']}", "feeTier": p["fee"],
            "pool": p["pool"], "token0": p["token0"], "token1": p["token1"],
            "dec0": p["dec0"], "dec1": p["dec1"], "eth_is_token0": p["eth_is_token0"],
            "rows": len(ds), "first": ds[0] if ds else None, "last": ds[-1] if ds else None,
            "matches_2026_09_dataset": match,
        })
    print(f"[{chain}] +{done}日（失敗 {fails}日） (RPC {rpc.n}回)")
    return out


def main():
    os.makedirs(OUT, exist_ok=True)
    spath = os.path.join(OUT, "pools.json")
    summary = {}
    if os.path.exists(spath):
        try:
            summary = {e["file"]: e for e in json.load(open(spath, encoding="utf-8"))}
        except Exception:
            summary = {}
    for chain, t in TARGETS.items():
        url = os.environ.get(t["rpc_env"], "")
        if not url:
            print(f"[{chain}] 環境変数 {t['rpc_env']} が未設定。スキップ")
            continue
        try:
            for e in run_chain(chain, t, RPC(url)):
                summary[e["file"]] = e
        except Exception as e:
            print(f"[{chain}] 中断しました（{e}）。取得済み分は保存済み")
    if summary:
        with open(spath, "w", encoding="utf-8") as f:
            json.dump([summary[k] for k in sorted(summary)], f, ensure_ascii=False, indent=2)
            f.write("\n")


if __name__ == "__main__":
    main()
