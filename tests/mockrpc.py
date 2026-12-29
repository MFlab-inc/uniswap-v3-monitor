# -*- coding: utf-8 -*-
"""テスト用の模擬 JSON-RPC サーバー。実際のブロックチェーンの代わりに、決まった規則で値を返す。
URL: http://127.0.0.1:<port>/<chain>/<mode>
  mode: ok / flaky（429を混ぜる）/ nobatch（まとめ送り非対応）/ limit<N>（N回成功したら以後は500）"""
import json, random, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

Q96 = 2 ** 96
SEL = {"getPool": "0x1698ee82", "slot0": "0x3850c7bd", "liquidity": "0x1a686502", "fg0": "0xf3058399",
       "fg1": "0x46141319", "token0": "0x0dfe1681", "token1": "0xd21220a7", "fee": "0xddca3f43",
       "decimals": "0x313ce567", "symbol": "0x95d89b41"}
BASE_SWITCH_TS = 1793923200          # 2026-11-06 00:00 UTC。ここから Base は1秒5ブロック


class Chain:
    def __init__(self, genesis, sec, switch_ts=None, per_sec=None):
        self.g, self.sec, self.per = genesis, sec, per_sec
        self.sw = None if switch_ts is None else (switch_ts - genesis) // sec   # 切り替えブロック
        self.sw_ts = None if switch_ts is None else genesis + self.sw * sec

    def ts(self, n):
        if self.sw is None or n <= self.sw:
            return self.g + n * self.sec
        return self.sw_ts + (n - self.sw) // self.per

    def block_at(self, t):
        """timestamp <= t である最後のブロック"""
        if self.sw is None or t <= self.sw_ts:
            return max(0, (t - self.g) // self.sec)
        return self.sw + (t - self.sw_ts) * self.per + (self.per - 1)

    def latest(self):
        return self.block_at(int(time.time()))


CHAINS = {
    "ethereum": Chain(1609459205, 12),                       # 2021-01-01 00:00:05（00:00 UTC がブロックの境目に乗らないようにする）
    "base": Chain(1686789346, 2, BASE_SWITCH_TS, 5),         # 実際の Base と同じ番号になる起点
    "optimism": Chain(1636675200, 2),
}

WETH_E, USDC_E, WBTC_E = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2", "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48", "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599"
WETH_B, USDC_B, CBBTC_B = "0x4200000000000000000000000000000000000006", "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913", "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf"
WETH_O, USDC_O, USDC_O2 = WETH_B, "0x0b2c639c533813f4aa9d7837caf62653d097ff85", "0x7f5c764cbc14f9669b88837ca1490cca17c31607"
FACT_E = "0x1f98431c8ad98523631ae4a59f267346ea31f984"
FACT_B = "0x33128a8fc17869897dce68ed026d694621f6fdfd"

TOKENS = {  # (chain, addr) -> (decimals, symbol)
    ("ethereum", WETH_E): (18, "WETH"), ("ethereum", USDC_E): (6, "USDC"), ("ethereum", WBTC_E): (8, "WBTC"),
    ("base", WETH_B): (18, "WETH"), ("base", USDC_B): (6, "USDC"), ("base", CBBTC_B): (8, "cbBTC"),
    ("optimism", WETH_O): (18, "WETH"), ("optimism", USDC_O): (6, "USDC"), ("optimism", USDC_O2): (6, "USDC.e"),
}
E5, E30 = "0x88e6a0c2ddd26feeb64f039a2c41296fcb3f5640", "0x8ad599c3a0ff1de082011efddc58f1908eb6e6d8"
B30 = "0x6c561b446416e1a00e8e93e221854d6ea4171372"
O5, O30 = "0x00000000000000000000000000000000000a0500", "0xc1738d90e2e26c35784a0d3e3d8a9f795074bca4"
XB5, XB30 = "0x00000000000000000000000000000000000b0500", "0x00000000000000000000000000000000000b3000"
XE5, XE30 = "0x00000000000000000000000000000000000e0500", "0x00000000000000000000000000000000000e3000"
POOLS = {  # (chain, addr) -> 設定
    ("ethereum", E5): dict(t0=USDC_E, t1=WETH_E, fee=500, created=0, seed=11, sq=int(18257 * Q96), liq=5 * 10 ** 18),
    ("ethereum", E30): dict(t0=USDC_E, t1=WETH_E, fee=3000, created=0, seed=12, sq=int(18300 * Q96), liq=6 * 10 ** 18),
    ("base", B30): dict(t0=WETH_B, t1=USDC_B, fee=3000, created=0, seed=21, sq=int(5.477e-5 * Q96), liq=3 * 10 ** 19),
    ("optimism", O5): dict(t0=WETH_O, t1=USDC_O, fee=500, created=0, seed=31, sq=int(5.477e-5 * Q96), liq=10 ** 17),
    ("optimism", O30): dict(t0=WETH_O, t1=USDC_O, fee=3000, created=0, seed=32, sq=int(5.48e-5 * Q96), liq=10 ** 18),
    ("base", XB5): dict(t0=WETH_B, t1=CBBTC_B, fee=500, seed=41, sq=int(1.732e-6 * Q96), liq=10 ** 16,
                        created=CHAINS["base"].block_at(1726142400)),      # 2024-09-12 12:00 UTC
    ("base", XB30): dict(t0=WETH_B, t1=CBBTC_B, fee=3000, seed=42, sq=int(1.74e-6 * Q96), liq=3 * 10 ** 16,
                         created=CHAINS["base"].block_at(1726207200)),     # 2024-09-13 06:00 UTC
    ("ethereum", XE5): dict(t0=WBTC_E, t1=WETH_E, fee=500, created=0, seed=51, sq=int(577350 * Q96), liq=10 ** 15),
    ("ethereum", XE30): dict(t0=WBTC_E, t1=WETH_E, fee=3000, created=0, seed=52, sq=int(577000 * Q96), liq=2 * 10 ** 15),
}
FACTORY = {  # (chain, factory, frozenset(tokens), fee) -> pool
    ("ethereum", FACT_E, frozenset((WETH_E, USDC_E)), 500): E5, ("ethereum", FACT_E, frozenset((WETH_E, USDC_E)), 3000): E30,
    ("ethereum", FACT_E, frozenset((WETH_E, WBTC_E)), 500): XE5, ("ethereum", FACT_E, frozenset((WETH_E, WBTC_E)), 3000): XE30,
    ("base", FACT_B, frozenset((WETH_B, USDC_B)), 3000): B30,
    ("base", FACT_B, frozenset((WETH_B, CBBTC_B)), 500): XB5, ("base", FACT_B, frozenset((WETH_B, CBBTC_B)), 3000): XB30,
    ("optimism", FACT_E, frozenset((WETH_O, USDC_O)), 500): O5, ("optimism", FACT_E, frozenset((WETH_O, USDC_O)), 3000): O30,
}
# 実データの目印（2026年9月の Base WETH/cbBTC）。XB30 だけがこの値を返す
OVERRIDE = {
    ("base", XB30, 19741327): (159109124414020579027742, -262379, 32869950617031332, 1564984183630284567529587591172577065557, 5357584956629251556727416120),
    ("base", XB30, 27517327): (119627446814137457364657, -268083, 19510998314994000, 2532954534571135763609911826852533779744692, 8056253661657086471519546751920),
    ("base", XB30, 35336527): (155752362180877370526383, -262805, 13027978864311171, 5119195852778322509615852699921304801082226, 14855980174686224520638387621254),
    ("base", XB30, 43069327): (135556692687823304469143, -265583, 91706225074272864, 6916390841807681852500029298278065909510293, 20753098002448147316035391150414),
    ("base", XB30, 50888527): (139079894616188682224047, -265070, 312579315724900327, 7513239596417327201172868269199923079343137, 22494339672528911562910341815388),
}


def state(chain, addr, n):
    """(sqrtPriceX96, tick, liquidity, fg0, fg1)。プール作成前は None"""
    p = POOLS[(chain, addr)]
    if n < p["created"]:
        return None
    if (chain, addr, n) in OVERRIDE:
        return OVERRIDE[(chain, addr, n)]
    s = p["seed"]
    return (p["sq"] + (n % 100000) * (p["sq"] // 10 ** 7), (n % 887) - 200000, p["liq"] + s * 7 + (n % 1000) * 13,
            s * 10 ** 30 + n * 10 ** 22, s * 10 ** 20 + n * 10 ** 12)


def w(v): return hex(v % 2 ** 256)[2:].rjust(64, "0")


def eth_call(chain, to, data, tag):
    c = CHAINS[chain]
    n = c.latest() if tag == "latest" else int(tag, 16)
    to, sel = to.lower(), data[:10]
    if sel == SEL["getPool"]:
        a, b, fee = "0x" + data[10 + 24:10 + 64], "0x" + data[74 + 24:74 + 64], int(data[138:202], 16)
        pool = FACTORY.get((chain, to, frozenset((a, b)), fee))
        return "0x" + (pool[2:].rjust(64, "0") if pool else "0" * 64)
    if (chain, to) in TOKENS:
        dec, sym = TOKENS[(chain, to)]
        if sel == SEL["decimals"]:
            return "0x" + w(dec)
        if sel == SEL["symbol"]:
            b = sym.encode()
            return "0x" + w(32) + w(len(b)) + b.hex().ljust(64, "0")
    if (chain, to) in POOLS:
        p, st = POOLS[(chain, to)], state(chain, to, n)
        if st is None:
            return "0x"
        if sel == SEL["token0"]: return "0x" + p["t0"][2:].rjust(64, "0")
        if sel == SEL["token1"]: return "0x" + p["t1"][2:].rjust(64, "0")
        if sel == SEL["fee"]: return "0x" + w(p["fee"])
        if sel == SEL["slot0"]: return "0x" + w(st[0]) + w(st[1]) + w(0) + w(1) + w(1) + w(0) + w(1)
        if sel == SEL["liquidity"]: return "0x" + w(st[2])
        if sel == SEL["fg0"]: return "0x" + w(st[3])
        if sel == SEL["fg1"]: return "0x" + w(st[4])
    return "0x"


STATS = {"http": 0, "calls": 0, "ok": {}, "by_method": {}}
LOCK = threading.Lock()
RNG = random.Random(7)


def handle_one(chain, o):
    m, p = o["method"], o.get("params", [])
    with LOCK:
        STATS["calls"] += 1
        STATS["by_method"][m] = STATS["by_method"].get(m, 0) + 1
    c = CHAINS[chain]
    if m == "eth_blockNumber": res = hex(c.latest())
    elif m == "eth_chainId": res = hex({"ethereum": 1, "base": 8453, "optimism": 10}[chain])
    elif m == "eth_getBlockByNumber":
        n = c.latest() if p[0] == "latest" else int(p[0], 16)
        res = None if n > c.latest() else {"number": hex(n), "timestamp": hex(c.ts(n))}
    elif m == "eth_call": res = eth_call(chain, p[0]["to"], p[0]["data"], p[1])
    else:
        return {"jsonrpc": "2.0", "id": o.get("id"), "error": {"code": -32601, "message": "method not found"}}
    return {"jsonrpc": "2.0", "id": o.get("id"), "result": res}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def _send(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def do_GET(self):
        if self.path == "/reset":
            with LOCK:
                STATS.update({"http": 0, "calls": 0, "ok": {}, "by_method": {}})
        self._send(200, STATS)

    def do_POST(self):
        _, chain, mode = (self.path.split("/") + ["ok"])[:3]
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with LOCK:
            STATS["http"] += 1
            k = chain + "/" + mode
            done = STATS["ok"].get(k, 0)
        if mode.startswith("limit") and done >= int(mode[5:]):
            return self._send(500, {"error": "down"})
        if mode == "flaky":
            r = RNG.random()
            if r < 0.15: return self._send(429, {"error": "slow down"})
            if r < 0.25: return self._send(200, {"jsonrpc": "2.0", "id": None, "error": {"code": 429, "message": "exceeded its compute units per second capacity"}})
            if r < 0.30 and isinstance(body, list):
                out = [handle_one(chain, o) for o in body]
                out[0] = {"jsonrpc": "2.0", "id": body[0]["id"], "error": {"code": -32005, "message": "rate limit"}}
                return self._send(200, out)
            if r < 0.33: return self._send(502, {"error": "bad gateway"})
        if mode == "nobatch" and isinstance(body, list):
            return self._send(200, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "batch requests are not supported"}})
        with LOCK:
            STATS["ok"][k] = done + 1
        out = [handle_one(chain, o) for o in body] if isinstance(body, list) else handle_one(chain, body)
        if isinstance(out, list): RNG.shuffle(out)          # 応答の順序が入れ替わっても正しく対応づくか
        self._send(200, out)


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8545
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
