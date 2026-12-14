"""P0 验收测试：断点续传不发请求、写入异常不死锁、中断不丢已完成结果。

用本地 ThreadingHTTPServer 造可控瓦片服务，统计每个请求，不碰任何公共地图服务。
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
from concurrent.futures import ThreadPoolExecutor, Future

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPT = os.path.join(ROOT, "tile_download.py")
sys.path.insert(0, ROOT)

import tile_download as T  # noqa: E402


def make_png(w=16, h=16, seed=0):
    """造一张确定性的小 PNG，seed 不同内容就不同（用来区分瓦片）。"""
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


class TileServer:
    """本地瓦片服务：记录请求次数，可切换 404 / 429 / 无效内容。"""

    def __init__(self):
        self.hits = 0
        self.lock = threading.Lock()
        self.mode = "ok"          # ok / 404 / notimg
        srv = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"          # 打开 keep-alive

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
                if srv.mode == "404":
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = (b"<html>error</html>" if srv.mode == "notimg"
                        else make_png(16, 16, z * 1000 + x * 10 + y))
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
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}/{{z}}/{{x}}/{{y}}.png"

    def reset(self):
        with self.lock:
            self.hits = 0

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def run_download(url, out_dir, max_z=2, min_z=0, bbox="0,0,0.02,0.02",
                 mode="mbtiles", probe=False, timeout=120):
    """用子进程跑一次完整下载，返回 (退出码, stdout)。"""
    env = dict(os.environ)
    env["TILE_PROBE"] = "1" if probe else "0"
    env.pop("HTTP_PROXY", None)
    env.pop("HTTPS_PROXY", None)
    env.pop("ALL_PROXY", None)
    env["NO_PROXY"] = "127.0.0.1,localhost"
    stdin = "\n".join([url, str(max_z), str(min_z), "", "4", out_dir, mode, bbox]) + "\n"
    p = subprocess.run([sys.executable, SCRIPT], input=stdin, text=True,
                       capture_output=True, env=env, timeout=timeout)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


class TestResume(unittest.TestCase):
    def setUp(self):
        self.srv = TileServer()
        self.tmp = tempfile.mkdtemp(prefix="td-test-")

    def tearDown(self):
        self.srv.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_first_run_then_rerun_sends_zero_requests(self):
        """核心验收：跑完再跑，正式下载请求数必须是 0。"""
        code, out = run_download(self.srv.url, self.tmp)
        self.assertEqual(code, 0, out)
        first = self.srv.hits
        self.assertGreater(first, 0, "首次应该有请求")
        self.assertIn("完成", out)

        self.srv.reset()
        code, out = run_download(self.srv.url, self.tmp)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.srv.hits, 0, f"重跑不该发任何请求，实际 {self.srv.hits}\n{out}")
        self.assertIn("无需下载", out)

    def test_partial_delete_downloads_only_missing(self):
        """删掉 5 张，重跑只补这 5 张。"""
        code, out = run_download(self.srv.url, self.tmp)
        self.assertEqual(code, 0, out)

        db = os.path.join(self.tmp, os.path.basename(self.tmp).lower() + ".mbtiles")
        conn = sqlite3.connect(db)
        rows = conn.execute(
            "SELECT zoom_level, tile_column, tile_row FROM tiles LIMIT 5").fetchall()
        self.assertEqual(len(rows), 5)
        for z, x, r in rows:
            conn.execute("DELETE FROM tiles WHERE zoom_level=? AND tile_column=? AND tile_row=?",
                         (z, x, r))
        conn.commit()
        conn.close()

        self.srv.reset()
        code, out = run_download(self.srv.url, self.tmp)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.srv.hits, 5, f"应该只补 5 张，实际 {self.srv.hits}\n{out}")

    def test_probe_result_reused_from_metadata_on_rerun(self):
        """已有库记过级别时，重跑连探测请求都不发。"""
        code, out = run_download(self.srv.url, self.tmp, max_z=2, probe=True)
        self.assertEqual(code, 0, out)
        self.assertIn("探测", out)

        self.srv.reset()
        code, out = run_download(self.srv.url, self.tmp, max_z=2, probe=True)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.srv.hits, 0, f"重跑不该发请求，实际 {self.srv.hits}\n{out}")
        self.assertIn("沿用库里记录的级别", out)

    def test_files_mode_rerun_skips(self):
        """散图模式同样零请求。"""
        code, out = run_download(self.srv.url, self.tmp, mode="files")
        self.assertEqual(code, 0, out)
        self.srv.reset()
        code, out = run_download(self.srv.url, self.tmp, mode="files")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.srv.hits, 0, out)

    def test_both_mode_fills_missing_side_from_local(self):
        """both 模式：删掉散图侧，重跑应从 MBTiles 本地补齐，不发请求。"""
        code, out = run_download(self.srv.url, self.tmp, mode="both")
        self.assertEqual(code, 0, out)

        removed = 0
        for root, _dirs, files in os.walk(self.tmp):
            for f in files:
                if f.endswith(".png"):
                    os.remove(os.path.join(root, f))
                    removed += 1
        self.assertGreater(removed, 0)

        self.srv.reset()
        code, out = run_download(self.srv.url, self.tmp, mode="both")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.srv.hits, 0, f"应该从本地补齐，实际发了 {self.srv.hits} 个请求\n{out}")
        self.assertIn("本地补齐", out)

    def test_source_mismatch_warns_but_does_not_silently_mix(self):
        """换数据源用同一目录，必须提示而不是默默混进同一个库。"""
        code, out = run_download(self.srv.url, self.tmp)
        self.assertEqual(code, 0, out)
        other = self.srv.url.replace("{y}.png", "{y}.jpg")
        code, out = run_download(other, self.tmp)   # 自动回答 N
        self.assertEqual(code, 0, out)
        self.assertIn("数据源", out)
        self.assertIn("已取消", out)

    def test_invalid_image_not_stored(self):
        """200 但返回 HTML，不能当瓦片存下来。"""
        self.srv.mode = "notimg"
        code, out = run_download(self.srv.url, self.tmp)
        self.assertEqual(code, 0, out)
        db = os.path.join(self.tmp, os.path.basename(self.tmp).lower() + ".mbtiles")
        if os.path.exists(db):
            conn = sqlite3.connect(db)
            n = conn.execute("SELECT COUNT(*) FROM tiles").fetchone()[0]
            conn.close()
            self.assertEqual(n, 0, "HTML 错误页不该写进库")
        self.assertIn("非图片", out)


class TestWriteFailure(unittest.TestCase):
    """写入端异常必须快速失败，不允许永久阻塞。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="td-wfail-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_writer_crash_sets_flag_and_put_raises(self):
        db = os.path.join(self.tmp, "t.mbtiles")
        s = T.MBTilesSink(db, ".png")

        def boom(conn, batch):
            raise sqlite3.OperationalError("disk I/O error")

        s._flush = boom
        for i in range(5):
            try:
                s.put(1, i, i, make_png())
            except RuntimeError:
                break

        deadline = time.time() + 5
        while not s.writer_failed.is_set() and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(s.writer_failed.is_set(), "写入异常后必须置位 writer_failed")

        with self.assertRaises(RuntimeError):
            for i in range(10000):
                s.put(1, i, i, make_png())

        t0 = time.time()
        with self.assertRaises(Exception):
            s.close()
        self.assertLess(time.time() - t0, T.MBTilesSink.JOIN_TIMEOUT + 5, "close 不允许无限等")

    def test_close_returns_and_flushes_remaining_batch(self):
        db = os.path.join(self.tmp, "ok.mbtiles")
        s = T.MBTilesSink(db, ".png")
        for i in range(10):
            s.put(0, i, i, make_png())
        s.close(min_z=0, max_z=0, bbox=(0, 0, 1, 1), name="t", source="abc")
        conn = sqlite3.connect(db)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM tiles").fetchone()[0], 10)
        self.assertEqual(
            conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        meta = dict(conn.execute("SELECT name, value FROM metadata").fetchall())
        conn.close()
        self.assertEqual(meta["source"], "abc")
        self.assertEqual(meta["maxzoom"], "0")


class TestDrainPending(unittest.TestCase):
    """中断收尾：已完成的 future 结果必须落盘。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="td-drain-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_completed_futures_are_persisted(self):
        db = os.path.join(self.tmp, "d.mbtiles")
        sink = T.MBTilesSink(db, ".png")

        ex = ThreadPoolExecutor(max_workers=1)
        done1 = Future(); done1.set_result((0, 1, 1, make_png(), None))
        done2 = Future(); done2.set_result((0, 2, 2, make_png(), None))
        pending_run = Future()                 # 未完成，应被取消
        ex.submit(time.sleep, 5)               # 占住唯一的 worker

        wrote, kept, bad, lost, size = T.drain_pending([done1, done2, pending_run], sink)
        ex.shutdown(wait=False, cancel_futures=True)
        sink.close(min_z=0, max_z=0)

        self.assertGreaterEqual(wrote, 2)
        conn = sqlite3.connect(db)
        n = conn.execute("SELECT COUNT(*) FROM tiles").fetchone()[0]
        conn.close()
        self.assertGreaterEqual(n, 2, "已完成的 future 结果不能丢")


if __name__ == "__main__":
    unittest.main(verbosity=2)
