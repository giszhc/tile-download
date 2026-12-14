"""P1 验收：非交互 CLI、全局限速、429 自适应、失败瓦片补下载、内置基准。

同 P0：只打本地 ThreadingHTTPServer。
"""
import os
import sys
import json
import time
import zlib
import shutil
import struct
import sqlite3
import tempfile
import threading
import subprocess
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPT = os.path.join(ROOT, "tile_download.py")
sys.path.insert(0, ROOT)

import tile_download as T  # noqa: E402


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


class Server:
    """可配置的本地瓦片服务：429 次数、指定瓦片 503、404、无效内容。"""

    def __init__(self):
        self.hits = 0
        self.lock = threading.Lock()
        self.fail_429_left = 0
        self.fail_tiles = set()          # (z,x,y) -> 503
        self.notimg_tiles = set()        # (z,x,y) -> 200 但非图片
        self.retry_after = "0"
        srv = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                with srv.lock:
                    srv.hits += 1
                try:
                    parts = self.path.split("?")[0].strip("/").split("/")
                    z, x, y = int(parts[0]), int(parts[1]), int(parts[2].split(".")[0])
                except Exception:
                    self.send_response(400)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if srv.fail_429_left > 0:
                    with srv.lock:
                        srv.fail_429_left -= 1
                    self.send_response(429)
                    self.send_header("Retry-After", srv.retry_after)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if (z, x, y) in srv.fail_tiles:
                    self.send_response(503)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if (z, x, y) in srv.notimg_tiles:
                    body = b"<html>no</html>"
                else:
                    body = make_png(16, 16, z * 1000 + x * 10 + y)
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

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def run_cli(args, timeout=180):
    env = dict(os.environ)
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        env.pop(k, None)
    env["NO_PROXY"] = "127.0.0.1,localhost"
    p = subprocess.run([sys.executable, SCRIPT] + args, text=True, capture_output=True,
                       env=env, timeout=timeout)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


class TestCLI(unittest.TestCase):
    def setUp(self):
        self.srv = Server()
        self.tmp = tempfile.mkdtemp(prefix="td-p1-")

    def tearDown(self):
        self.srv.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_cli_noninteractive_download(self):
        rc, out = run_cli(["--url", self.srv.url, "--max-zoom", "2", "--min-zoom", "0",
                           "--bbox", "0,0,0.02,0.02", "--output", self.tmp,
                           "--workers", "4", "--no-probe"])
        self.assertEqual(rc, 0, out)
        self.assertIn("完成", out)
        db = [f for f in os.listdir(self.tmp) if f.endswith(".mbtiles")]
        self.assertEqual(len(db), 1)
        conn = sqlite3.connect(os.path.join(self.tmp, db[0]))
        self.assertGreater(conn.execute("SELECT COUNT(*) FROM tiles").fetchone()[0], 0)
        conn.close()

    def test_config_file_and_cli_override(self):
        cfg = os.path.join(self.tmp, "cfg.json")
        with open(cfg, "w", encoding="utf-8") as f:
            json.dump({"max_zoom": 1, "format": "files", "workers": 2}, f)
        outdir = os.path.join(self.tmp, "cfgout")
        rc, out = run_cli(["--config", cfg, "--url", self.srv.url, "--bbox", "0,0,0.02,0.02",
                           "--output", outdir, "--no-probe", "--max-zoom", "2"])
        self.assertEqual(rc, 0, out)
        # 命令行 --max-zoom 2 应覆盖配置文件里的 1
        self.assertIn("0–2 级", out)
        pngs = sum(1 for r, _d, fs in os.walk(outdir) for f in fs if f.endswith(".png"))
        self.assertGreater(pngs, 0, "配置里的 format=files 应生效")

    def test_rate_limit_caps_requests_per_second(self):
        """--max-rps 10 下 7 张至少要 0.5 秒（不然限速器没生效）。"""
        t0 = time.time()
        rc, out = run_cli(["--url", self.srv.url, "--max-zoom", "3", "--bbox", "0,0,0.02,0.02",
                           "--output", self.tmp, "--workers", "8", "--max-rps", "10",
                           "--no-probe"])
        el = time.time() - t0
        self.assertEqual(rc, 0, out)
        self.assertGreaterEqual(el, 0.5, f"限速 10 rps 下 {el:.2f}s 太快了\n{out}")

    def test_429_halves_concurrency_and_retries(self):
        self.srv.fail_429_left = 2
        rc, out = run_cli(["--url", self.srv.url, "--max-zoom", "2", "--bbox", "0,0,0.02,0.02",
                           "--output", self.tmp, "--workers", "8", "--no-probe",
                           "--retries", "3"])
        self.assertEqual(rc, 0, out)
        self.assertIn("完成", out)
        self.assertIn("429", out)

    def test_aimd_window(self):
        a = T.Aimd(16, start=16)
        self.assertEqual(a.current(), 16)
        a.on_429(1.0)
        self.assertEqual(a.current(), 8)
        self.assertGreater(a.cooldown(), 0)
        for _ in range(40):          # 窗口到期 + 全成功 -> 加性增长
            a.record(True)
            a._win_start = time.time() - 3
        self.assertGreaterEqual(a.current(), 9)

    def test_failed_log_and_retry_failed(self):
        """503 的瓦片进 failed_tiles.jsonl，恢复后 --retry-failed 只补它。"""
        target = (0, 0, 0)
        self.srv.fail_tiles.add(target)
        rc, out = run_cli(["--url", self.srv.url, "--max-zoom", "1", "--bbox", "0,0,0.02,0.02",
                           "--output", self.tmp, "--workers", "4", "--no-probe",
                           "--retries", "0"])
        self.assertEqual(rc, 0, out)
        fl = os.path.join(self.tmp, "failed_tiles.jsonl")
        self.assertTrue(os.path.exists(fl), "应有失败记录文件")
        with open(fl, encoding="utf-8") as fh:
            recs = [json.loads(l) for l in fh if l.strip()]
        self.assertTrue(any((r["z"], r["x"], r["y"]) == target for r in recs), recs)

        self.srv.fail_tiles.clear()
        self.srv.reset()
        rc, out = run_cli(["--url", self.srv.url, "--output", self.tmp,
                           "--retry-failed", "--no-probe", "--workers", "4"])
        self.assertEqual(rc, 0, out)
        self.assertIn("补下载", out)
        self.assertEqual(self.srv.hits, 1, f"只该补那 1 张，实际 {self.srv.hits}\n{out}")

    def test_benchmark_flag(self):
        rc, out = run_cli(["--benchmark"], timeout=180)
        self.assertEqual(rc, 0, out)
        self.assertIn("张/秒", out)


class TestConfigFormat(unittest.TestCase):
    """JSON 配置的固定格式：模板生成、未知字段警告、类型错误/缺 url 报错。"""

    def setUp(self):
        self.srv = Server()
        self.tmp = tempfile.mkdtemp(prefix="td-cfg-")

    def tearDown(self):
        self.srv.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, obj, name="c.json"):
        p = os.path.join(self.tmp, name)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(obj, f)
        return p

    def test_write_config_template(self):
        p = os.path.join(self.tmp, "t.json")
        rc, out = run_cli(["--write-config", p])
        self.assertEqual(rc, 0, out)
        self.assertIn("示例配置", out)
        with open(p, encoding="utf-8") as f:
            cfg = json.load(f)
        self.assertIn("defaults", cfg)
        self.assertIn("tasks", cfg)
        # 模板本身要通过校验
        warns, errs = T.validate_config(cfg)
        self.assertEqual(errs, [])

    def test_type_error_exits_nonzero(self):
        cfg = self._write({"defaults": {"workers": "abc"},
                           "tasks": [{"url": self.srv.url, "output": self.tmp}]})
        rc, out = run_cli(["--config", cfg])
        self.assertNotEqual(rc, 0, out)
        self.assertIn("应为整数", out)

    def test_missing_url(self):
        cfg = self._write({"tasks": [{"output": self.tmp}]})
        rc, out = run_cli(["--config", cfg])
        self.assertNotEqual(rc, 0, out)
        self.assertIn("缺少 url", out)

    def test_unknown_field_warns_and_still_runs(self):
        cfg = self._write({"url": self.srv.url, "output": self.tmp,
                           "bbox": "0,0,0.02,0.02", "max_zoom": 1, "no_probe": True,
                           "workerz": 8})
        rc, out = run_cli(["--config", cfg])
        self.assertEqual(rc, 0, out)
        self.assertIn("workerz 不认识", out)
        self.assertIn("完成", out)

    def test_bad_json_reports_cleanly(self):
        p = os.path.join(self.tmp, "bad.json")
        with open(p, "w", encoding="utf-8") as f:
            f.write("{not json")
        rc, out = run_cli(["--config", p])
        self.assertNotEqual(rc, 0, out)
        self.assertIn("不是合法 JSON", out)


class TestBatch(unittest.TestCase):
    """配置文件 tasks 数组：一个进程顺序跑多个任务，各自输出目录。"""

    def setUp(self):
        self.srv = Server()
        self.tmp = tempfile.mkdtemp(prefix="td-batch-")

    def tearDown(self):
        self.srv.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _cfg(self):
        return {
            "defaults": {"bbox": "0,0,0.02,0.02", "max_zoom": 2, "workers": 4,
                         "no_probe": True},
            "tasks": [
                {"name": "a", "url": self.srv.url, "output": os.path.join(self.tmp, "a")},
                {"name": "b", "url": self.srv.url, "output": os.path.join(self.tmp, "b")},
            ],
        }

    def test_batch_runs_all_tasks(self):
        cfg = os.path.join(self.tmp, "tasks.json")
        with open(cfg, "w", encoding="utf-8") as f:
            json.dump(self._cfg(), f)
        rc, out = run_cli(["--config", cfg], timeout=180)
        self.assertEqual(rc, 0, out)
        self.assertIn("批量任务：2 个", out)
        self.assertIn("批量结束：成功 2/2", out)
        for d in ("a", "b"):
            db = [f for f in os.listdir(os.path.join(self.tmp, d)) if f.endswith(".mbtiles")]
            self.assertEqual(len(db), 1, f"{d} 应有 mbtiles")
            conn = sqlite3.connect(os.path.join(self.tmp, d, db[0]))
            n = conn.execute("SELECT COUNT(*) FROM tiles").fetchone()[0]
            conn.close()
            self.assertGreater(n, 0)

    def test_batch_failure_does_not_stop_others(self):
        c = self._cfg()
        c["tasks"][0]["url"] = "http://127.0.0.1:1/{z}/{x}/{y}.png"   # 连不上
        cfg = os.path.join(self.tmp, "tasks.json")
        with open(cfg, "w", encoding="utf-8") as f:
            json.dump(c, f)
        rc, out = run_cli(["--config", cfg], timeout=180)
        self.assertNotEqual(rc, 0, "有失败任务应返回非零")
        self.assertIn("成功 1/2", out)
        self.assertIn("批量结束", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
