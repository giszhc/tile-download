"""断点续传基准：对比 main（优化前）与当前分支（优化后）。

只打本地 ThreadingHTTPServer，不碰公共地图服务。

用法：
    python benchmarks/bench_resume.py [--tiles-zoom 6]
"""
import os
import sys
import json
import time
import zlib
import shutil
import struct
import sqlite3
import argparse
import tempfile
import threading
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
LEGACY = os.path.join(HERE, "_legacy_tile_download.py")
CURRENT = os.path.join(ROOT, "tile_download.py")


def make_png(w=16, h=16, seed=0):
    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))
    raw = bytearray()
    for y in range(h):
        raw.append(0)
        for x in range(w):
            raw += bytes(((seed * 7 + x) & 0xFF, (seed * 13 + y) & 0xFF, seed & 0xFF))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
            + chunk(b"IEND", b""))


_CACHE = {}


class Server:
    def __init__(self, delay=0.0):
        self.hits = 0
        self.bytes = 0
        self.lock = threading.Lock()
        self.delay = delay
        srv = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                try:
                    parts = self.path.split("?")[0].strip("/").split("/")
                    z, x, y = int(parts[0]), int(parts[1]), int(parts[2].split(".")[0])
                except Exception:
                    self.send_response(400)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                key = (z, x, y)
                body = _CACHE.get(key)
                if body is None:
                    body = make_png(16, 16, z * 100000 + x * 100 + y)
                    _CACHE[key] = body
                if srv.delay:
                    time.sleep(srv.delay)
                with srv.lock:
                    srv.hits += 1
                    srv.bytes += len(body)
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}/{{z}}/{{x}}/{{y}}.png"

    def reset(self):
        with self.lock:
            self.hits = 0
            self.bytes = 0

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def run(script, url, out_dir, max_z, probe, mode="mbtiles", workers=8):
    env = dict(os.environ)
    env["TILE_PROBE"] = "1" if probe else "0"
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        env.pop(k, None)
    env["NO_PROXY"] = "127.0.0.1,localhost"
    stdin = "\n".join([url, str(max_z), "0", "", str(workers), out_dir, mode, ""]) + "\n"
    t0 = time.time()
    p = subprocess.run([sys.executable, script], input=stdin, text=True,
                       capture_output=True, env=env, timeout=1800)
    return time.time() - t0, p.returncode, (p.stdout or "") + (p.stderr or "")


def count_tiles(out_dir):
    for f in os.listdir(out_dir):
        if f.endswith(".mbtiles"):
            conn = sqlite3.connect(os.path.join(out_dir, f))
            try:
                return conn.execute("SELECT COUNT(*) FROM tiles").fetchone()[0]
            finally:
                conn.close()
    n = 0
    for _root, _dirs, files in os.walk(out_dir):
        n += sum(1 for f in files if f.endswith(".png"))
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tiles-zoom", type=int, default=6, help="最大级别，6 约 5461 张")
    ap.add_argument("--delay", type=float, default=0.0, help="每请求人为延迟(秒)")
    ap.add_argument("--repeat", type=int, default=3, help="每项重复次数，取中位数")
    args = ap.parse_args()

    if not os.path.exists(LEGACY):
        print(f"缺少 {LEGACY}，先生成：git show main:tile_download.py > {LEGACY}")
        sys.exit(1)

    srv = Server(args.delay)
    tmp = tempfile.mkdtemp(prefix="td-bench-")
    rows = []
    try:
        for name, script, probe in (("优化前(main)", LEGACY, True),
                                    ("优化后(branch)", CURRENT, False)):
            base = os.path.join(tmp, "cur" if "branch" in name else "old")
            for scenario in ("首次下载", "完整续传", "缺失 5% 后续传"):
                out = os.path.join(base, scenario.replace(" ", ""))
                os.makedirs(out, exist_ok=True)
                if scenario != "首次下载":
                    # 续传场景先预置一个完整的库（这次不计入统计）
                    srv.reset()
                    run(script, srv.url, out, args.tiles_zoom, probe)

                times, hits = [], []
                for i in range(args.repeat):
                    if scenario == "首次下载" and i > 0:
                        shutil.rmtree(out, ignore_errors=True)
                        os.makedirs(out, exist_ok=True)
                    if scenario == "缺失 5% 后续传":
                        db = next((os.path.join(out, f) for f in os.listdir(out)
                                   if f.endswith(".mbtiles")), None)
                        if db and os.path.exists(db):
                            conn = sqlite3.connect(db)
                            conn.execute(
                                "DELETE FROM tiles WHERE rowid IN "
                                "(SELECT rowid FROM tiles LIMIT (SELECT COUNT(*)/20 FROM tiles))")
                            conn.commit()
                            conn.close()
                    srv.reset()
                    dt, code, log = run(script, srv.url, out, args.tiles_zoom, probe)
                    if code != 0:
                        print(log[-2000:])
                        raise SystemExit(f"{name} {scenario} 退出码 {code}")
                    times.append(dt)
                    hits.append(srv.hits)

                times.sort()
                hits.sort()
                med = lambda xs: xs[len(xs) // 2]
                rows.append({
                    "实现": name,
                    "场景": scenario,
                    "中位耗时(s)": round(med(times), 2),
                    "请求数(中位)": med(hits),
                    "库内瓦片": count_tiles(os.path.join(base, "首次下载")),
                })
                print(f"{name:<16} {scenario:<14} "
                      f"{rows[-1]['中位耗时(s)']:>8.2f}s  请求 {rows[-1]['请求数(中位)']:>7}")

        out_json = os.path.join(HERE, "bench_result.json")
        with open(out_json, "w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False, indent=2)
        print(f"\n结果写入 {out_json}")
    finally:
        srv.close()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
