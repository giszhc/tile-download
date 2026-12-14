#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""
底图瓦片下载脚本（标准 XYZ 切片）

防反爬：随机 UA / 随机 Referer / 请求抖动 / 并发限流 / 指数退避重试 / 429 退避
性能：每线程持久连接（keep-alive）+ 高并发，实测吞吐可达浏览器的同量级
中断：Ctrl+C 优雅收工，已下载的瓦片与预览页照常保留
零三方依赖（纯标准库），uv run 或 python 直接跑均可。
下载完自动在输出根目录生成 Leaflet 预览页 index.html（256 / 512 等非标准瓦片尺寸自动识别）。
"""
import os
import sys
import math
import time
import random
import threading
import argparse
import itertools
import hashlib
import queue
import json
import socket
import sqlite3
import traceback
import http.client
import http.server
import urllib.request
from collections import deque
from urllib.parse import urlparse
from concurrent.futures import (ThreadPoolExecutor, as_completed, CancelledError,
                                wait, FIRST_COMPLETED)

# ---------- 参数（按需调）----------
USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:125.0) Gecko/20100101 Firefox/125.0",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1",
]
DEFAULT_SUBDOMAINS = ["a", "b", "c"]   # 未填子域时的默认
CONCURRENCY = 16                  # 并发线程数（每线程一条持久连接）
DELAY_MIN = 0.02                  # 每次请求前随机延时下限(秒)，只为打散节奏
DELAY_MAX = 0.08                  # 上限
MAX_RETRIES = 3
TIMEOUT = 20
VALID_EXT = (".png", ".jpg", ".jpeg", ".webp", ".gif")
TILE_SIZE = 0     # 预览页瓦片像素尺寸；0 = 按下载到的第一张图自动识别（256/512/128 都支持）

PROBE_ENABLED = os.environ.get("TILE_PROBE", "1") != "0"   # 设 TILE_PROBE=0 可关闭
PROBE_SAMPLES = 6      # 每级采样几张瓦片用于判定占位图
PROBE_MIN_SAMPLES = 2  # 有效样本少于这个数就判定不了，放行（宁可多下，不误杀）
SKIP_EXISTING = True   # 散图模式下，已存在且非空的瓦片跳过（断点续传）
WINDOW_FACTOR = 4      # 在途任务上限 = 并发 × 该系数（不一次性排队百万任务）
OUTPUT_MODE = "mbtiles"  # 默认输出格式：mbtiles / files / both
MB_BATCH = 2000        # MBTiles 每批提交行数（实测最划算的批量大小）

_tls = threading.local()          # 线程本地：持久连接 + 固定子域
_sub_seq = itertools.count()
_PROXY = {}                       # 环境变量代理，init_proxy() 时填充
_stop = threading.Event()         # Ctrl+C 时置位，worker 立刻收工

# 1x1 透明 GIF，预览页缺图兜底用
TRANSPARENT_GIF = (b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\x00\x00\x00"
                   b"!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;")


def init_proxy():
    global _PROXY
    try:
        _PROXY = urllib.request.getproxies() or {}
    except Exception:
        _PROXY = {}


_LOOPBACK = ("localhost", "127.0.0.1", "::1", "0.0.0.0")


def _proxy_url(scheme, host=None):
    """该走代理就返回代理地址，否则返回 None。

    本地地址一律直连 —— 自建 / 内网瓦片服务很常见，套上代理反而连不上。
    """
    if host and (host in _LOOPBACK or host.endswith(".local")):
        return None
    if host:
        try:
            if urllib.request.proxy_bypass(host):    # 尊重 no_proxy / 系统绕过列表
                return None
        except Exception:
            pass
    return _PROXY.get(scheme) or _PROXY.get("all")


def _sleep(sec):
    """可分片打断的 sleep；返回 False 表示期间收到了停止信号。"""
    end = time.time() + sec
    while True:
        remain = end - time.time()
        if remain <= 0:
            return True
        if _stop.is_set():
            return False
        time.sleep(min(0.1, remain))


def build_headers():
    return {
        "User-Agent": random.choice(USER_AGENTS),
        "Accept": "image/avif,image/webp,image/png,image/*,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": random.choice([
            "https://www.google.com/",
            "https://www.openstreetmap.org/",
            "https://map.baidu.com/",
        ]),
        "Connection": "keep-alive",
    }


def input_line(prompt):
    """裸读一行，stdin 关闭时返回空串而不是抛 EOFError。"""
    try:
        return input(prompt).strip()
    except EOFError:
        return ""


def ask(prompt, default):
    try:
        val = input(f"{prompt} [{default}]: ").strip()
    except EOFError:                       # 脚本化调用，stdin 已经喂完
        return default
    return val or default


def ask_yes(prompt, default="n"):
    """读一行 y/N；stdin 喂完时按默认值走，不抛异常。"""
    try:
        ans = input(f"{prompt} [{default}]: ").strip().lower()
    except EOFError:
        return default
    return ans or default


def parse_subdomains(text):
    """支持 ["1","2","3"] / 1,2,3 / [1,2,3] 三种写法，返回字符串列表。"""
    text = text.strip()
    if not text:
        return DEFAULT_SUBDOMAINS
    try:
        import json
        if text.startswith("["):
            return [str(v) for v in json.loads(text)]
    except Exception:
        pass
    text = text.strip("[]")
    return [v.strip().strip('"').strip("'") for v in text.split(",") if v.strip()]


def guess_ext(url_template):
    """从地址推测瓦片扩展名，识别不出就按 png。"""
    path = urlparse(url_template).path
    ext = os.path.splitext(path)[1].lower()
    return ext if ext in VALID_EXT else ".png"


def parse_template(url_template):
    """把 {s}/{z}/{x}/{y} 模板拆成 协议 / 主机模板 / 路径模板。"""
    u = urlparse(url_template)
    scheme = u.scheme or "http"
    path = u.path or "/"
    if u.query:
        path += "?" + u.query
    return scheme, u.netloc, path


def image_size(data):
    """从字节头读图片像素尺寸，认不出返回 None。纯标准库，只解析头部。

    每种格式各自检查所需的最短长度，别用一个统一的阈值一刀切 ——
    否则短的合法头（比如小尺寸 WebP）会被误判成未知格式。
    """
    if len(data) < 16:
        return None
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:   # PNG: IHDR
        return (int.from_bytes(data[16:20], "big"),
                int.from_bytes(data[20:24], "big"))
    if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:  # GIF: 逻辑屏幕
        return (int.from_bytes(data[6:8], "little"),
                int.from_bytes(data[8:10], "little"))
    if data[:2] == b"\xff\xd8":                                 # JPEG: 找 SOF 段
        i, n = 2, len(data)
        while i + 9 < n:
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            seglen = int.from_bytes(data[i + 2:i + 4], "big")
            if seglen < 2:                                      # 段长非法，别继续瞎跳
                return None
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                          0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                return (int.from_bytes(data[i + 7:i + 9], "big"),
                        int.from_bytes(data[i + 5:i + 7], "big"))
            i += 2 + seglen
        return None
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":            # WebP 三种子格式
        fmt = data[12:16]
        if fmt == b"VP8X" and len(data) >= 30:                   # 扩展格式：24 位画布尺寸
            return (int.from_bytes(data[24:27], "little") + 1,
                    int.from_bytes(data[27:30], "little") + 1)
        if fmt == b"VP8 " and len(data) >= 30:                   # 有损：帧标签+起始码后是 2 字节宽高
            return (int.from_bytes(data[26:28], "little") & 0x3FFF,
                    int.from_bytes(data[28:30], "little") & 0x3FFF)
        if fmt == b"VP8L" and len(data) >= 25:                   # 无损：14 位宽 + 14 位高
            bits = int.from_bytes(data[21:25], "little")
            return ((bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1)
    return None


def lon_to_x(lon, z):
    return int((lon + 180.0) / 360.0 * (2 ** z))


def lat_to_y(lat, z):
    rad = math.radians(lat)
    return int((1.0 - math.asinh(math.tan(rad)) / math.pi) / 2.0 * (2 ** z))


def tile_range_for_bbox(bbox, z):
    if bbox is None:
        n = 2 ** z
        return 0, n - 1, 0, n - 1
    lon1, lat1, lon2, lat2 = bbox
    x1, x2 = lon_to_x(lon1, z), lon_to_x(lon2, z)
    y1, y2 = lat_to_y(lat1, z), lat_to_y(lat2, z)
    return min(x1, x2), max(x1, x2), min(y1, y2), max(y1, y2)


def _drop_conn():
    conn = getattr(_tls, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
    _tls.conn = None
    _tls.key = None


def _get_conn(scheme, host, port):
    """取本线程的持久连接；目标或代理变了、连接不可用就重建。"""
    key = (scheme, host, port)
    conn = getattr(_tls, "conn", None)
    if conn is not None and getattr(_tls, "key", None) == key:
        return conn
    _drop_conn()
    purl = _proxy_url(scheme, host)
    if purl:
        p = urlparse(purl if "://" in purl else "http://" + purl)
        pport = p.port or (443 if p.scheme == "https" else 80)
        if scheme == "https":
            conn = http.client.HTTPSConnection(p.hostname, pport, timeout=TIMEOUT)
            conn.set_tunnel(host, port)                 # CONNECT 隧道
        else:
            conn = http.client.HTTPConnection(p.hostname, pport, timeout=TIMEOUT)
        conn._via_proxy = True
    elif scheme == "https":
        conn = http.client.HTTPSConnection(host, port, timeout=TIMEOUT)
    else:
        conn = http.client.HTTPConnection(host, port, timeout=TIMEOUT)
    _tls.conn = conn
    _tls.key = key
    return conn


def _thread_sub(subdomains):
    """每个线程固定一个子域 —— 连接可复用，请求也自然分散到多台服务器。"""
    sub = getattr(_tls, "sub", None)
    if sub is None:
        sub = subdomains[next(_sub_seq) % len(subdomains)]
        _tls.sub = sub
    return sub


MAX_BODY = 32 * 1024 * 1024      # 单张瓦片响应体上限，防异常大响应吃内存
MAX_REDIRECTS = 5


def _retry_after_seconds(value, default):
    """解析 Retry-After。只认秒数形式，解析不了就用默认退避。"""
    if value:
        try:
            return min(120.0, max(0.0, float(value)))
        except (TypeError, ValueError):
            pass
    return default


def fetch(tpl, z, x, y, subdomains, retries=MAX_RETRIES, stats=None, aimd=None, limiter=None):
    """取一张瓦片。返回 (z, x, y, data, err)。

    成功时 data 有值、err 为 None；404 是正常情况（err 为 ('404', ...)、data 为 None）；
    其余失败 err 是 (kind, detail)，kind 用于失败记录和统计分类。
    """
    if _stop.is_set():                                  # 已收到 Ctrl+C，不再发起请求
        return z, x, y, None, ("stopped", "")

    scheme, netloc_t, path_t = tpl
    host_t, _, port_t = netloc_t.partition(":")
    host = host_t.replace("{s}", _thread_sub(subdomains))
    port = int(port_t) if port_t else (443 if scheme == "https" else 80)
    path = (path_t.replace("{z}", str(z))
                  .replace("{x}", str(x))
                  .replace("{y}", str(y)))
    last_err = ("network", "unknown")

    for attempt in range(retries + 1):
        if _stop.is_set():
            return z, x, y, None, ("stopped", "")
        if limiter is not None:                         # 全局限速：重试也要过令牌桶
            limiter.acquire()
        if aimd is not None:                            # 429 之后全员冷却，别各重各的
            cool = aimd.cooldown()
            if cool > 0 and not _sleep(cool):
                return z, x, y, None, ("stopped", "")
        if attempt > 0 and stats is not None:
            stats.retry()
        if not _sleep(random.uniform(DELAY_MIN, DELAY_MAX)):  # 轻微抖动，避免整齐脉冲
            return z, x, y, None, ("stopped", "")

        t0 = time.time()
        try:
            conn = _get_conn(scheme, host, port)
            req_path = path
            headers = build_headers()
            if getattr(conn, "_via_proxy", False) and scheme == "http":
                req_path = f"http://{host}:{port}{path}"   # 代理走绝对 URI
                headers["Host"] = f"{host}:{port}"
            conn.request("GET", req_path, headers=headers)
            resp = conn.getresponse()
            status = resp.status
            # 最多读上限多一点：正常瓦片就几十 KB，超了说明响应不对，别往内存里灌
            data = resp.read(MAX_BODY + 1)
            too_big = len(data) > MAX_BODY
            if too_big:
                data = b""
            retry_after = resp.getheader("Retry-After")
            location = resp.getheader("Location")
            if stats is not None:
                stats.request(status, time.time() - t0, len(data))

            if status == 200 and data:
                return z, x, y, data, None
            if status == 200 and not data:
                last_err = ("empty", "200 但响应体为空")
                return z, x, y, None, last_err
            if too_big:
                last_err = ("toolarge", f">{MAX_BODY} 字节")
                return z, x, y, None, last_err
            if status == 404:
                return z, x, y, None, ("404", "not found")
            if status in (301, 302, 303, 307, 308) and location and attempt < retries:
                u = urlparse(location)
                scheme = u.scheme or scheme
                host = u.hostname or host
                port = u.port or (443 if scheme == "https" else 80)
                path = (u.path or "/") + (("?" + u.query) if u.query else "")
                _drop_conn()
                last_err = ("redirect", location)
                continue
            if status == 429:                           # 被限流
                _drop_conn()
                wait = _retry_after_seconds(retry_after, 3 * (2 ** attempt))
                if aimd is not None:
                    aimd.on_429(wait)
                if attempt < retries and not _sleep(wait):
                    return z, x, y, None, ("stopped", "")
                last_err = ("429", f"retry-after={retry_after}")
                continue
            if status in (500, 502, 503, 504):
                _drop_conn()
                if aimd is not None:
                    aimd.on_5xx()
                if attempt < retries and not _sleep(1 + attempt):
                    return z, x, y, None, ("stopped", "")
                last_err = (str(status), f"server error {status}")
                continue
            last_err = (str(status), f"unexpected status {status}")
            return z, x, y, None, last_err
        except socket.timeout:
            _drop_conn()
            last_err = ("timeout", "read timeout")
        except Exception as e:                          # 服务端关连接等，重连重试
            _drop_conn()
            last_err = ("network", f"{type(e).__name__}: {e}")
        # 重试次数用完就到此为止，不再白睡一轮
        if attempt < retries and not _sleep(0.5 * (attempt + 1)):
            return z, x, y, None, ("stopped", "")
    return z, x, y, None, last_err


class RateLimiter:
    """全局令牌桶：每秒最多 rps 个请求（含重试）。rps<=0 表示不限。"""

    def __init__(self, rps):
        self.rps = float(rps or 0)
        self._lock = threading.Lock()
        self._next = 0.0

    def acquire(self):
        if self.rps <= 0:
            return
        with self._lock:
            now = time.time()
            wait = max(0.0, self._next - now)
            self._next = max(now, self._next) + 1.0 / self.rps
        if wait > 0:
            _sleep(wait)


class Aimd:
    """自适应并发窗口：加性增长（稳定时 +1），乘性降低（429 时减半）。

    上限永远是用户填的并发数，只会在 [2, max] 之间收缩和恢复。
    429 时置一个共享冷却时间，所有线程一起等 —— 否则各线程独立重试会打成风暴。
    """

    def __init__(self, max_limit, start=16):
        self.max = max(1, int(max_limit))
        self.limit = min(max(1, int(start)), self.max)
        self._lock = threading.Lock()
        self._win_start = time.time()
        self._total = 0
        self._ok = 0
        self._429 = 0
        self._cool_until = 0.0

    def current(self):
        return self.limit

    def cooldown(self):
        return max(0.0, self._cool_until - time.time())

    def on_429(self, wait):
        with self._lock:
            self.limit = max(2, self.limit // 2)
            self._cool_until = max(self._cool_until, time.time() + min(float(wait), 30.0))
            self._429 += 1

    def on_5xx(self):
        with self._lock:
            self.limit = max(2, self.limit - max(1, self.limit // 4))

    def record(self, ok):
        with self._lock:
            self._total += 1
            if ok:
                self._ok += 1
            now = time.time()
            if now - self._win_start >= 2.0:
                rate = self._ok / max(1, self._total)
                if self._429 == 0 and rate >= 0.95 and self.limit < self.max:
                    self.limit += 1
                self._win_start = now
                self._total = self._ok = self._429 = 0


class Stats:
    """实时统计，线程安全，供进度行使用。"""

    def __init__(self):
        self._lock = threading.Lock()
        self.requests = 0
        self.ok = 0
        self.errors = 0
        self.count_429 = 0
        self.retries = 0
        self.bytes = 0
        self.lat = deque(maxlen=400)

    def request(self, status, latency, nbytes):
        with self._lock:
            self.requests += 1
            self.bytes += nbytes
            self.lat.append(latency)
            if 200 <= status < 400:
                self.ok += 1
            else:
                self.errors += 1
            if status == 429:
                self.count_429 += 1

    def retry(self):
        with self._lock:
            self.retries += 1

    def snapshot(self):
        with self._lock:
            lat = sorted(self.lat)
            n = len(lat)
            p95 = lat[min(n - 1, int(n * 0.95))] if n else 0.0
            return {
                "requests": self.requests, "ok": self.ok, "errors": self.errors,
                "r429": self.count_429, "retries": self.retries, "bytes": self.bytes,
                "p95": p95, "avg": (sum(lat) / n) if n else 0.0,
            }


def is_retryable(kind):
    """429 / 5xx / 超时 / 网络错误 / 空响应 可以补下载；404 和内容问题不算。"""
    return kind in ("429", "500", "502", "503", "504", "timeout", "network",
                    "empty", "toolarge")


class FailedLog:
    """失败瓦片记录（jsonl）。--retry-failed 靠它定位要补哪几张。"""

    def __init__(self, path, source):
        self.path = path
        self.source = source
        self._lock = threading.Lock()

    def add(self, z, x, y, kind, detail, attempts):
        rec = {"z": z, "x": x, "y": y, "source": self.source, "kind": kind,
               "detail": str(detail), "attempts": attempts,
               "time": time.strftime("%Y-%m-%d %H:%M:%S")}
        with self._lock:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def load(self, retryable_only=True):
        """读回本数据源的失败记录，同一张瓦片只留最后一条。"""
        if not os.path.exists(self.path):
            return []
        uniq = {}
        with open(self.path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if rec.get("source") != self.source:
                    continue
                if retryable_only and not is_retryable(rec.get("kind", "")):
                    continue
                uniq[(rec.get("z"), rec.get("x"), rec.get("y"))] = rec
        return list(uniq.values())

    def rewrite(self, remaining):
        """补下载成功后，把记录重写成只保留仍失败的。"""
        tmp = self.path + ".tmp"
        with self._lock:
            with open(tmp, "w", encoding="utf-8") as f:
                for r in remaining:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
            os.replace(tmp, self.path)


def is_image(data):
    """只认常见瓦片格式的魔数。

    很多服务出错时也回 200，但内容是 HTML 错误页或 JSON 提示，
    直接落盘会得到一堆 .png 后缀的文本垃圾 —— 先挡掉。
    """
    if not data or len(data) < 12:
        return False
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return True
    if data[:2] == b"\xff\xd8":                      # JPEG
        return True
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return True
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return True
    return False


def digest(data):
    return hashlib.blake2b(data, digest_size=8).digest()


def sample_points(bbox, z, n=PROBE_SAMPLES):
    """在范围内均匀取样，返回去重后的 (x, y)。

    低级别时多个经纬度会落到同一张瓦片，去重后可能不足 n 个 ——
    那种情况下没法靠「内容是否相同」判断，交给调用方放行。
    """
    if bbox:
        lon1, lat1, lon2, lat2 = bbox
        lon1, lon2 = min(lon1, lon2), max(lon1, lon2)
        lat1, lat2 = min(lat1, lat2), max(lat1, lat2)
    else:
        lon1, lat1, lon2, lat2 = -180.0, -85.05, 180.0, 85.05
    pad_lon, pad_lat = (lon2 - lon1) * 0.08, (lat2 - lat1) * 0.08
    lon1, lon2 = lon1 + pad_lon, lon2 - pad_lon
    lat1, lat2 = lat1 + pad_lat, lat2 - pad_lat
    cols = 3 if n >= 6 else 2
    rows = max(1, (n + cols - 1) // cols)
    pts = []
    for i in range(cols):
        for j in range(rows):
            lon = lon1 + (lon2 - lon1) * (i / max(cols - 1, 1))
            lat = lat1 + (lat2 - lat1) * (j / max(rows - 1, 1))
            xy = (lon_to_x(lon, z), lat_to_y(lat, z))
            if xy not in pts:
                pts.append(xy)
    return pts


def _probe_many(tpl, subdomains, bbox, zs, workers):
    """一次并发取多级采样瓦片的指纹，返回 (采样点表, {z: [指纹...]})，失败/非图片为 None。

    探测必须并发 —— 目标服务单请求 1~3s 很常见，17 个级别串行要几分钟。
    """
    plan = {z: sample_points(bbox, z) for z in zs}
    out = {z: [None] * len(plan[z]) for z in zs}
    jobs = {}
    ex = ThreadPoolExecutor(max_workers=max(1, workers))
    try:
        for z in zs:
            for i, (x, y) in enumerate(plan[z]):
                jobs[ex.submit(fetch, tpl, z, x, y, subdomains, 1)] = (z, i)
        for fut in as_completed(jobs):
            z, i = jobs[fut]
            try:
                _, _, _, data, _err = fut.result()
            except Exception:
                data = None
            out[z][i] = digest(data) if (data and is_image(data)) else None
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    return plan, out


def probe_max_zoom(tpl, subdomains, want_max, min_z, bbox, workers=8):
    """探测服务真正能提供到第几级。

    判据不能用状态码：实测大量底图服务对超出范围的级别照样回 200 + 一张
    占位图（空白 / 「无此级别数据」提示图）。所以按内容判，从用户填的最大级
    往下看每级内部有没有差异：

      - 同级多张瓦片内容不同 → 真实瓦片，这就是上限，停。
      - 同级全同，但和更高一级那张「全同图」不一样 → 这是该区域合法的空白瓦片
        （海域 / 无测绘数据），级别本身支持，也算上限。
      - 同级全同，且和更高一级完全一致 → 服务在拿同一张图糊弄，超出范围。

    一路判到最小级别都无差异，说明这个范围本身就全是空白：不改级别。
    宁可多下几级，也不能误砍掉真有数据的级别。

    返回 (实际最大级别, 说明行列表)。
    """
    notes = []
    floor = max(0, min_z)
    levels = list(range(want_max, floor - 1, -1))

    # 先只打最高一级：上限就是用户填的级别时，这一次探测就能收工
    plan, sigs = _probe_many(tpl, subdomains, bbox, [want_max], workers)
    if len({s for s in sigs[want_max] if s}) >= 2:
        return want_max, notes

    rest = levels[1:]
    if rest:
        plan2, sigs2 = _probe_many(tpl, subdomains, bbox, rest, workers)
        plan.update(plan2)
        sigs.update(sigs2)

    prev_sig = None          # 更高一级那张「全同图」的指纹
    for z in levels:
        pts = plan[z]
        if len(pts) < PROBE_MIN_SAMPLES:
            # 采样不足就判不了，绝不能顺手把上限砍到这一级
            notes.append(f"{z} 级去重后仅 {len(pts)} 张瓦片，采样不足，判定中止")
            return want_max, notes
        valid = [s for s in sigs[z] if s]
        if len(valid) < PROBE_MIN_SAMPLES:
            # 网络抖成这样不能怪服务，也别乱砍级别
            notes.append(f"{z} 级有效样本仅 {len(valid)} 个，跳过判定")
            return want_max, notes
        uniq = set(valid)
        if len(uniq) >= 2:
            # 同级内容有差异 = 真实瓦片，这就是真实上限
            if z != want_max:
                notes.append(f"实际可用上限为 {z} 级，已从 {want_max} 级自动下调")
            return z, notes
        only = next(iter(uniq))
        if prev_sig is not None and only == prev_sig:
            # 和更高一级返回同一张图 —— 服务在拿占位图糊弄，这级下不到东西
            notes.append(f"{z} 级与更高一级返回同一张图 → 超出服务范围，跳过")
            continue
        if z == want_max:
            # 最高级就全同：没有更高一级可比，判不出这是占位图还是区域空白，
            # 先记下内容继续往下找，等出现不同内容时再定上限
            prev_sig = only
            continue
        prev_sig = only
        # 全同但与高级别不同：这是该区域合法的空白瓦片（海域 / 无测绘数据）
        notes.append(f"{z} 级内容一致但不同于高级别 → 区域空白瓦片，级别可用")
        notes.append(f"实际可用上限为 {z} 级，已从 {want_max} 级自动下调")
        return z, notes
    notes.append(f"{floor}–{want_max} 级探测结果全同，判定不出上限，保持原设置")
    return want_max, notes


PREVIEW_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>底图瓦片预览</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"/>
<style>
  html,body{margin:0;height:100%;background:#f5f6f8}
  #map{position:absolute;inset:0}
  #info{position:absolute;z-index:1000;left:10px;bottom:10px;background:#fff;color:#222;
        padding:6px 10px;border-radius:6px;font:12px/1.6 system-ui,-apple-system,sans-serif;
        box-shadow:0 1px 4px rgba(0,0,0,.25)}
  #zoom{position:absolute;z-index:1000;right:10px;top:10px;background:#1f6feb;color:#fff;
        padding:6px 12px;border-radius:6px;font:600 13px/1.4 system-ui,-apple-system,sans-serif;
        box-shadow:0 1px 4px rgba(0,0,0,.3);user-select:none}
</style>
</head>
<body>
<div id="map"></div>
<div id="zoom">级别 --</div>
<div id="info">本地瓦片 · 级别 __MINZ__–__MAXZ__ · 瓦片 __TILESIZE__px · 只爬了范围内瓦片，范围外为空白</div>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<script>
  var map = L.map('map', {attributionControl: false, zoomControl: true})
             .setView([__LAT__, __LNG__], __ZOOM__);
  var zoomEl = document.getElementById('zoom');
  // 显示的是瓦片所在目录的级别，不是 Leaflet 的内部缩放刻度
  function showZoom(){ zoomEl.textContent = '级别 ' + (map.getZoom() + __ZOFFSET__); }
  map.on('zoomend', showZoom);       // 缩放结束就刷新
  map.on('load', showZoom);
  showZoom();
  L.tileLayer('__PREFIX__{z}/{x}/{y}__EXT__', {
    minZoom: __MINZOOM__,
    maxZoom: __MAXZOOM__,
    minNativeZoom: __MINZOOM__,
    maxNativeZoom: __MAXZOOM__,
    tileSize: __TILESIZE__,
    zoomOffset: __ZOFFSET__,
    keepBuffer: 4,
    errorTileUrl: 'data:image/gif;base64,R0lGODlhAQABAAAAACH5BAEKAAEALAAAAAABAAEAAAICTAEAOw=='
  }).addTo(map);
</script>
</body>
</html>
"""


class FileSink:
    """散图输出：输出目录/z/x/y.png。

    NTFS 上写小文件实测约 300 张/秒，几十万张时这就是硬瓶颈 ——
    这也是 MBTiles 存在的理由。
    """

    def __init__(self, out_dir, ext):
        self.out_dir, self.ext = out_dir, ext
        self.saved = self.skipped = 0
        self._made = set()                 # 建过的目录，避免每张都 makedirs

    def _path(self, z, x, y):
        return os.path.join(self.out_dir, str(z), str(x), f"{y}{self.ext}")

    def contains(self, z, x, y):
        """存在且确实是一张图才算命中 —— 中断可能留下半截文件，不能当缓存。"""
        fp = self._path(z, x, y)
        try:
            if os.path.getsize(fp) < 16:
                return False
            with open(fp, "rb") as f:
                return is_image(f.read(16))
        except OSError:
            return False

    def read(self, z, x, y):
        try:
            with open(self._path(z, x, y), "rb") as f:
                return f.read()
        except OSError:
            return None

    def put(self, z, x, y, data):
        fp = self._path(z, x, y)
        if SKIP_EXISTING and self.contains(z, x, y):
            self.skipped += 1
            return False
        p = os.path.dirname(fp)
        if p not in self._made:
            os.makedirs(p, exist_ok=True)
            if len(self._made) > 8192:          # 有界，别让缓存无限长
                self._made.clear()
            self._made.add(p)
        # 先写临时文件再原子替换：中断不会留下半张图
        tmp = fp + ".part"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, fp)
        self.saved += 1
        return True

    def close(self, **kw):
        pass


def _tile_key(z, x, y):
    """把 (z,x,y) 压成一个整数，几十万张也只占几 MB 内存。"""
    return (z << 48) | (x << 24) | y


def read_existing_meta(db_path):
    """读已有 MBTiles 的 maxzoom / 数据源指纹 / 瓦片数。

    用来两件事：避免对同一个库重复跑级别探测（探测会发几十个请求）；
    发现输出目录被另一个数据源用过时提前警告，别把两套瓦片混进一个库。
    """
    if not os.path.exists(db_path):
        return None, None, 0
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA busy_timeout=5000")

        def one(key):
            row = conn.execute("SELECT value FROM metadata WHERE name=?", (key,)).fetchone()
            return row[0] if row else None

        n = conn.execute("SELECT COUNT(*) FROM tiles").fetchone()[0]
        mz = one("maxzoom")
        src = one("source")
        return (int(mz) if mz and mz.isdigit() else None), src, n
    except Exception:
        return None, None, 0
    finally:
        if conn is not None:
            conn.close()


class MBTilesSink:
    """MBTiles 单文件输出（SQLite），批量事务提交，实测约 4.5 万张/秒。

    写入走单独一条线程 —— sqlite3 连接不能跨线程用，而且顺序批量提交
    比多线程各写各的快得多。队列有上限，写不过来时 put 会阻塞形成背压。

    支持断点续传：启动时把库里已有的瓦片读进内存，命中就跳过，
    Ctrl+C 中断后重跑不会重下已经拿到的。
    """

    FLUSH_INTERVAL = 1.0    # 秒：没攒满也提交，低速时不会长时间不落盘
    PUT_TIMEOUT = 1.0       # 队列满时单次等待，用来定期检查写入线程还活着没
    JOIN_TIMEOUT = 30.0     # 收尾等写入线程的上限，绝不无限等
    LAZY_INDEX_ABOVE = 1_000_000   # 存量超过这个数就按 zoom 分段加载索引

    def __init__(self, path, ext, synchronous="NORMAL", batch_size=2000,
                 queue_mb=64, queue_size=8192):
        self.path, self.ext = path, ext
        self.synchronous = synchronous
        self.batch_size = max(1, int(batch_size))
        self.queue_limit = max(0, int(queue_mb * 1024 * 1024))   # 0 = 只限条数
        self.saved = self.skipped = 0
        self.existing = set()
        self.lazy = False
        self._loaded_z = None
        self._queued = 0
        self._qlock = threading.Lock()
        self.err = None
        self.writer_failed = threading.Event()   # 写入线程挂了，主线程别再往里塞
        self.q = queue.Queue(maxsize=max(1, int(queue_size)))
        self._load_existing()
        self._t = threading.Thread(target=self._writer, daemon=True)
        self._t.start()

    def _load_existing(self):
        conn = sqlite3.connect(self.path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA cache_size=-16000")      # 16MB 页缓存
        conn.execute("CREATE TABLE IF NOT EXISTS tiles ("
                     "zoom_level INTEGER, tile_column INTEGER, "
                     "tile_row INTEGER, tile_data BLOB)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS tile_index ON tiles "
                     "(zoom_level, tile_column, tile_row)")
        conn.execute("CREATE TABLE IF NOT EXISTS metadata (name TEXT, value TEXT)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS name ON metadata (name)")
        conn.commit()
        total = 0
        try:
            total = conn.execute("SELECT COUNT(*) FROM tiles").fetchone()[0]
        except sqlite3.OperationalError:
            pass
        if total > self.LAZY_INDEX_ABOVE:
            # 千万级还全量常驻内存不现实：改成按 zoom 分段加载（任务按 z 递增生成，
            # 同一时刻只会用到当前这一级）
            self.lazy = True
            print(f"  -> 库里已有 {total:,} 张瓦片，索引改为按级别分段加载")
        elif total:
            try:
                # 库里存的是 TMS 行号，转回 XYZ 的 y 再比对
                for z, x, r in conn.execute(
                        "SELECT zoom_level, tile_column, tile_row FROM tiles"):
                    self.existing.add(_tile_key(z, x, (1 << z) - 1 - r))
            except sqlite3.OperationalError:
                pass
            print(f"  -> 库里已有 {total:,} 张瓦片，本次自动跳过")
        conn.close()

    def _load_zoom(self, z):
        conn = sqlite3.connect(self.path)
        try:
            self.existing = set()
            for x, r in conn.execute(
                    "SELECT tile_column, tile_row FROM tiles WHERE zoom_level=?", (z,)):
                self.existing.add(_tile_key(z, x, (1 << z) - 1 - r))
        except sqlite3.OperationalError:
            self.existing = set()
        finally:
            conn.close()
        self._loaded_z = z

    def _writer(self):
        conn = None
        try:
            conn = sqlite3.connect(self.path)
            conn.execute("PRAGMA journal_mode=WAL")
            # NORMAL：WAL 下只在 checkpoint 时落盘，崩溃最多丢最后一批事务，
            # 但不会像 OFF 那样有损坏数据库的风险。
            conn.execute(f"PRAGMA synchronous={self.synchronous}")
            conn.execute("PRAGMA busy_timeout=10000")
            batch = []
            deadline = time.time() + self.FLUSH_INTERVAL
            while True:
                timeout = max(0.01, deadline - time.time())
                try:
                    item = self.q.get(timeout=timeout)
                except queue.Empty:
                    if batch:                          # 到点了，先落一批
                        self._flush(conn, batch)
                        batch = []
                    deadline = time.time() + self.FLUSH_INTERVAL
                    continue
                if item is None:                       # 收工信号
                    break
                with self._qlock:
                    self._queued -= len(item[3])
                batch.append(item)
                if len(batch) >= self.batch_size:
                    self._flush(conn, batch)
                    batch = []
                    deadline = time.time() + self.FLUSH_INTERVAL
            if batch:
                self._flush(conn, batch)
            conn.commit()
        except Exception as e:                          # 交给主线程抛，别在子线程静默
            self.err = e
            self.writer_failed.set()                    # 让 put 别再往死队列里塞
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def _flush(self, conn, batch):
        # MBTiles 是 TMS 行号：tile_row = 2^z - 1 - y，跟 XYZ 的 y 上下相反。
        # 用 IGNORE 而不是 REPLACE：已经判过重，真撞上也不该无意义地重写一遍。
        conn.executemany(
            "INSERT OR IGNORE INTO tiles VALUES (?,?,?,?)",
            ((z, x, (1 << z) - 1 - y, data) for (z, x, y, data) in batch))
        conn.commit()
        self.saved += len(batch)                        # 只有提交成功才计入已落盘

    def contains(self, z, x, y):
        if self.lazy and self._loaded_z != z:
            self._load_zoom(z)                          # 大库：切到哪级加载哪级
        return _tile_key(z, x, y) in self.existing

    def read(self, z, x, y):
        """取出已存瓦片，both 模式从这边补齐散图时用。"""
        conn = sqlite3.connect(self.path)
        try:
            row = conn.execute(
                "SELECT tile_data FROM tiles WHERE zoom_level=? "
                "AND tile_column=? AND tile_row=?",
                (z, x, (1 << z) - 1 - y)).fetchone()
        finally:
            conn.close()
        return row[0] if row else None

    def put(self, z, x, y, data):
        k = _tile_key(z, x, y)
        if SKIP_EXISTING and k in self.existing:
            self.skipped += 1                          # 断点续传：库里已经有这张
            return False
        size = len(data)
        while True:
            if self.writer_failed.is_set():
                # 写入线程已经退出，再塞只会让主线程永久卡在队列上
                raise RuntimeError(f"MBTiles 写入线程已失败：{self.err}")
            if self.queue_limit and (self._queued + size) > self.queue_limit:
                time.sleep(0.05)                       # 队列字节已满，等写线程消化
                continue
            try:
                self.q.put((z, x, y, data), timeout=self.PUT_TIMEOUT)
                break
            except queue.Full:
                continue                               # 定期回来检查写入线程
        with self._qlock:
            self._queued += size
        self.existing.add(k)
        return True

    def close(self, min_z=0, max_z=0, bbox=None, name="聆境瓦片下载器", source=None):
        if not self.writer_failed.is_set():
            try:
                self.q.put(None, timeout=5.0)
            except queue.Full:
                self.writer_failed.set()
                if self.err is None:
                    self.err = RuntimeError("写入队列长时间排不空，收尾超时")
        self._t.join(timeout=self.JOIN_TIMEOUT)
        if self._t.is_alive():
            self.writer_failed.set()
            if self.err is None:
                self.err = RuntimeError(f"写入线程 {self.JOIN_TIMEOUT:.0f} 秒内没有退出")
        if self.err:
            raise self.err
        conn = sqlite3.connect(self.path)
        try:
            conn.execute("PRAGMA busy_timeout=10000")
            if bbox:
                bounds = ",".join(f"{v:.6f}" for v in bbox)
            else:
                bounds = "-180.000000,-85.051129,180.000000,85.051129"
            meta = [("name", name), ("format", self.ext.lstrip(".")),
                    ("minzoom", str(min_z)), ("maxzoom", str(max_z)),
                    ("bounds", bounds), ("type", "baselayer"), ("version", "1.1")]
            if source:
                meta.append(("source", source))     # 数据源指纹，防不同源混进同一个库
            conn.executemany("INSERT OR REPLACE INTO metadata VALUES (?,?)", meta)
            conn.commit()
            # 收尾把 WAL 合并回主库，保证拷走单个 .mbtiles 就能用
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()


class MultiSink:
    """both 模式：同时写 MBTiles 和散图。"""

    def __init__(self, sinks):
        self.sinks = sinks

    def contains(self, z, x, y):
        """两种存储都有才算命中；缺一种就得补齐。"""
        return all(s.contains(z, x, y) for s in self.sinks)

    def fill_local(self, z, x, y):
        """从已有的那份补到缺的那份，补成了就完全不用联网。"""
        data = None
        for s in self.sinks:
            if s.contains(z, x, y):
                data = s.read(z, x, y)
                if data:
                    break
        if not data:
            return False
        for s in self.sinks:
            if not s.contains(z, x, y) and s.put(z, x, y, data):
                return True
        return False

    def put(self, z, x, y, data):
        ok = False
        for s in self.sinks:
            ok = s.put(z, x, y, data) or ok
        return ok

    def close(self, **kw):
        for s in self.sinks:
            s.close(**kw)


def drain_pending(pending, sink):
    """Ctrl+C 收尾：先把已完成的 future 结果落盘，再取消还没跑的。

    以前直接 cancel + shutdown，那批「已经拿到图、但还没写」的结果就跟着
    future 一起丢了。返回 (写入, 跳过, 非图片, 失败, 样本尺寸)。
    """
    wrote = kept = bad = lost = 0
    size = 0
    for fut in list(pending):
        if fut.cancelled():
            continue
        if not fut.done():
            fut.cancel()                     # 还没跑起来的直接作废，不再等它
            continue
        try:
            z, x, y, data, _err = fut.result()
        except CancelledError:
            continue
        except Exception:
            lost += 1
            continue
        if data and is_image(data):
            try:
                if sink.put(z, x, y, data):
                    wrote += 1
                    if not size:
                        sz = image_size(data)
                        if sz:
                            size = sz[0]
                else:
                    kept += 1
            except Exception:
                lost += 1                    # 写入端已经坏了，如实计为失败
        elif data:
            bad += 1                         # 200 但不是图片
        else:
            lost += 1
    return wrote, kept, bad, lost, size


def write_preview(out_dir, ext, min_z, max_z, bbox, tile_size=256,
                  url_prefix="", index_name="index.html"):
    """在输出根目录生成 Leaflet 预览页。

    瓦片不一定是 256px —— 512px 的「高清」瓦片很常见。Leaflet 要求
    tileSize * 2^(zoom + zoomOffset) == 256 * 2^zoom 地理位置才对得上，
    所以按实际像素尺寸反推 zoomOffset，再把 minZoom/maxZoom 换算到地图刻度。
    """
    if bbox:
        lon1, lat1, lon2, lat2 = bbox
        lat, lng = (lat1 + lat2) / 2.0, (lon1 + lon2) / 2.0
    else:
        lat, lng = 0.0, 0.0
    tile_size = tile_size or 256
    zoom_offset = int(round(math.log2(256.0 / tile_size)))
    zoom = min_z if min_z > 0 else (1 if max_z >= 1 else 0)
    html = (PREVIEW_HTML
            .replace("__LAT__", f"{lat:.6f}")
            .replace("__LNG__", f"{lng:.6f}")
            .replace("__ZOOM__", str(zoom - zoom_offset))
            .replace("__MINZ__", str(min_z))
            .replace("__MAXZ__", str(max_z))
            .replace("__MINZOOM__", str(min_z - zoom_offset))
            .replace("__MAXZOOM__", str(max_z - zoom_offset))
            .replace("__TILESIZE__", str(tile_size))
            .replace("__ZOFFSET__", str(zoom_offset))
            .replace("__PREFIX__", url_prefix)
            .replace("__EXT__", ext))
    path = os.path.join(out_dir, index_name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(html)
    return path


def serve_mbtiles(target, port=8000):
    """把目录（或指定 .mbtiles）用本地 HTTP 服务出来，供预览页取瓦片。

    MBTiles 是单文件数据库，浏览器没法当瓦片目录读，必须过一层查询。
    这段内置在脚本里而不是另生成一个 .py —— 打包成 exe 的目标机器上没有
    Python，独立 .py 根本起不来。
    """
    if os.path.isdir(target):
        dbs = [f for f in os.listdir(target) if f.lower().endswith(".mbtiles")]
        if not dbs:
            print(f"{target} 里没找到 .mbtiles")
            return
        root = target
        db = os.path.join(target, dbs[0])
    else:
        root = os.path.dirname(os.path.abspath(target))
        db = target
        # 预览页是相对路径，得放在库所在目录一起服务
    mime = "image/png"
    try:
        conn = sqlite3.connect(db)
        row = conn.execute("SELECT value FROM metadata WHERE name='format'").fetchone()
        conn.close()
        if row and row[0]:
            mime = "image/" + row[0]
    except Exception as e:
        print(f"读不了 {db}：{e}")
        return

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=root, **kw)

        def do_GET(self):
            path = urlparse(self.path).path
            if not path.startswith("/tiles/"):
                return super().do_GET()
            try:
                z, x, y = (int(v) for v in path[len("/tiles/"):].split(".")[0].split("/")[:3])
            except Exception:
                return self.send_error(400)
            c = sqlite3.connect(db)
            # 预览页用 XYZ 的 y，库里存的是 TMS 行号，查之前翻一次
            r = c.execute("SELECT tile_data FROM tiles WHERE zoom_level=? "
                          "AND tile_column=? AND tile_row=?",
                          (z, x, (1 << z) - 1 - y)).fetchone()
            c.close()
            if not r:
                return self.send_error(404)
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(r[0])))
            self.end_headers()
            self.wfile.write(r[0])

        def log_message(self, *a):
            pass

    httpd = None
    for p in range(port, port + 10):                 # 端口被占就往后挪
        try:
            httpd = http.server.ThreadingHTTPServer(("127.0.0.1", p), Handler)
            port = p
            break
        except OSError:
            continue
    if not httpd:
        print(f"{port}–{port + 9} 端口都被占用，起不来。")
        return
    print(f"预览：http://127.0.0.1:{port}/index.html    （Ctrl+C 退出）")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出。")
    finally:
        httpd.server_close()


def write_preview_launcher(out_dir):
    """生成双击即用的预览启动脚本。

    打包成 exe 后目标机器没有 Python，所以脚本里写的必须是可执行文件
    自己的路径（sys.executable），而不是 python xxx.py。
    """
    if getattr(sys, "frozen", False):                # PyInstaller 产物
        argv = [sys.executable]
    else:
        argv = [sys.executable, os.path.abspath(sys.argv[0])]
    argv += ["--serve", os.path.abspath(out_dir)]
    line = " ".join(f'"{a}"' for a in argv)

    if os.name == "nt":
        path = os.path.join(out_dir, "preview.cmd")
        body = "@echo off\r\nchcp 65001 >nul\r\n" + line + "\r\npause\r\n"
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(body)
    else:
        # macOS 双击 .command 会在终端里执行；同时给 Linux 用
        path = os.path.join(out_dir, "preview.command")
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write("#!/bin/sh\n" + line + "\n")
        os.chmod(path, 0o755)
    return path


def write_mbtiles_preview(out_dir, db_path, ext, min_z, max_z, bbox,
                          tile_size=256, index_name="index.html"):
    """MBTiles 不能像散图那样双击打开，所以配一个双击即可的本地预览服务。"""
    index = write_preview(out_dir, ext, min_z, max_z, bbox, tile_size,
                          url_prefix="tiles/", index_name=index_name)
    return index, write_preview_launcher(out_dir)


def build_parser():
    p = argparse.ArgumentParser(
        prog="聆境瓦片下载器",
        description="下载 XYZ 瓦片底图。不带 --url 就进交互模式；带了就全自动。")
    p.add_argument("--url", help="底图服务地址，含 {z}/{x}/{y}，可选 {s}")
    p.add_argument("--min-zoom", type=int, help="最小级别")
    p.add_argument("--max-zoom", type=int, help="最大级别")
    p.add_argument("--bbox", help="minlon,minlat,maxlon,maxlat")
    p.add_argument("--workers", type=int, help="最大并发数（自适应窗口的上限）")
    p.add_argument("--max-rps", type=float, default=0, help="全局每秒请求上限，0=不限")
    p.add_argument("--output", help="输出目录")
    p.add_argument("--format", choices=("mbtiles", "files", "both"), help="输出格式")
    p.add_argument("--subdomains", help='子域，如 ["1","2"] 或 1,2')
    p.add_argument("--batch-size", type=int, default=MB_BATCH, help="MBTiles 每批事务行数")
    p.add_argument("--queue-size", type=int, default=8192, help="MBTiles 写入队列条数上限")
    p.add_argument("--queue-mb", type=int, default=64, help="MBTiles 写入队列字节上限(MB)")
    p.add_argument("--timeout", type=float, help="单请求超时(秒)")
    p.add_argument("--retries", type=int, help="失败重试次数")
    p.add_argument("--retry-failed", action="store_true", help="只补下载上次失败的瓦片")
    p.add_argument("--no-probe", action="store_true", help="关闭级别自动探测")
    p.add_argument("--config", help="JSON 配置文件；命令行参数优先")
    p.add_argument("--write-config", help="把示例配置模板写到该路径后退出")
    p.add_argument("--benchmark", action="store_true", help="跑一次本地基准后退出")
    return p


def run_benchmark():
    """--benchmark：本地起一个瓦片服务跑 1365 张，报告真实吞吐。"""
    import struct
    import zlib
    import tempfile

    def png(seed):
        raw = bytearray()
        for y in range(16):
            raw.append(0)
            for x in range(16):
                raw += bytes(((seed + x) & 255, (seed * 3 + y) & 255, seed & 255))

        def chunk(tag, d):
            return (struct.pack(">I", len(d)) + tag + d
                    + struct.pack(">I", zlib.crc32(tag + d) & 0xFFFFFFFF))
        return (b"\x89PNG\r\n\x1a\n"
                + chunk(b"IHDR", struct.pack(">IIBBBBB", 16, 16, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
                + chunk(b"IEND", b""))

    cache = {}

    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            try:
                parts = self.path.strip("/").split("/")
                z, x, y = int(parts[0]), int(parts[1]), int(parts[2].split(".")[0])
            except Exception:
                z = x = y = 0
            key = (z, x, y)
            body = cache.get(key)
            if body is None:
                body = png((z * 1000 + x * 10 + y) % 250)
                cache[key] = body
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    tiles = []
    for z in range(6):
        n = 1 << z
        for x in range(n):
            for y in range(n):
                tiles.append((z, x, y))
    print(f"本地基准：{len(tiles)} 张，16 并发，输出到临时目录……")
    out = tempfile.mkdtemp(prefix="td-bench-")
    try:
        o = options = {
            "url": f"http://127.0.0.1:{port}/{{z}}/{{x}}/{{y}}.png",
            "min_z": 0, "max_z": 5, "bbox": None, "subs": ["a"], "workers": 16,
            "out": out, "mode": "mbtiles", "rps": 0, "probe": False,
            "batch": MB_BATCH, "qsize": 8192, "qmb": 64, "retry_failed": False,
        }
        t0 = time.time()
        _run_download(o)
        el = time.time() - t0
        print(f"基准完成：{len(tiles)} 张 / {el:.2f}s = {len(tiles) / el:.0f} 张/秒")
    finally:
        srv.shutdown()
        srv.server_close()


def _run_download(o):
    """核心流程。o 是已经解析好的参数字典（交互和 CLI 都汇聚到这里）。"""
    url = o["url"]
    max_z = int(o["max_z"])
    min_z = int(o["min_z"])
    subdomains = o["subs"]
    concurrency = max(1, int(o["workers"]))
    out_dir = o["out"]
    mode = o["mode"]
    bbox = o["bbox"]
    retry_failed = o.get("retry_failed", False)
    if "{s}" in url and o.get("show_subs", True):
        print(f"  -> 使用的子域：{subdomains}")

    init_proxy()
    if _PROXY:
        print(f"  -> 环境变量里检测到代理：{_PROXY}（本地/内网地址自动直连）")
    ext = guess_ext(url)
    tpl = parse_template(url)

    os.makedirs(out_dir, exist_ok=True)
    db_name = os.path.basename(os.path.abspath(out_dir)).lower() or "tiles"
    db_path = os.path.join(out_dir, db_name + ".mbtiles")
    src_id = hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]
    failed_log = FailedLog(os.path.join(out_dir, "failed_tiles.jsonl"), src_id)

    prev_max, prev_src, prev_n = (None, None, 0)
    if mode in ("mbtiles", "both"):
        prev_max, prev_src, prev_n = read_existing_meta(db_path)
        if prev_src and prev_src != src_id:
            print(f"  -> 警告：{os.path.basename(db_path)} 记录的数据源是 {prev_src}，"
                  f"当前地址是 {src_id}")
            print("     继续会把两个服务的瓦片混进同一个库，换个输出目录更安全")
            if ask_yes("仍要继续？") != "y":
                print("已取消。")
                sys.exit(0)

    # --retry-failed：只补上次可重试的失败，不重新枚举整个范围
    retry_list = None
    if retry_failed:
        retry_list = failed_log.load(retryable_only=True)
        if not retry_list:
            print("没有需要补下载的失败瓦片。")
            return
        print(f"  -> 补下载：{len(retry_list)} 张上次失败的瓦片")

    # 先把级别对齐到服务真实能力，再算总量。否则会照着用户填的 19 级算出几十万张
    # 根本拿不到数据的瓦片，白跑请求、白占磁盘。
    if not retry_failed and o.get("probe", True) and max_z > min_z:
        if prev_max is not None and prev_n > 0:
            # 这个库上次已经探过并把结果记进 metadata 了，不必再发一轮探测请求
            print(f"  -> 沿用库里记录的级别：最高 {prev_max} 级（跳过探测）")
            if prev_max < max_z:
                max_z = prev_max
        elif bbox is None:
            # 全球范围下采样点大半落在服务覆盖区之外，每一级都只能取到同一张
            # 空白图，探测必然误判成「级别不支持」，一路砍到 0 级。
            print("  -> 未填裁剪范围（全球）：跳过级别探测")
            print("     区域服务在全球采样只能取到空白瓦片，会被误判成「级别不支持」")
            print("     建议填裁剪范围后重跑；这次按你填的级别直接下")
        else:
            print(f"探测真实可用级别（从 {max_z} 级往下，并发取样）……")
            real_max, notes = probe_max_zoom(
                tpl, subdomains, max_z, min_z, bbox, workers=min(concurrency, 12))
            for line in notes:
                print(f"  -> {line}")
            if real_max < max(min_z, 1) and real_max < max_z:
                # 砍到 0 级这种结果一定是判定错了，别照着执行
                print(f"  -> 探测结果 {real_max} 级明显异常，判定不可信，保持原设置 {max_z} 级")
                print("     确认服务真有数据后，可设 PROBE_ENABLED = False 彻底跳过探测")
            elif real_max != max_z:
                print(f"  -> 最大级别：{max_z} → {real_max}")
                max_z = real_max
    if max_z < min_z:
        print(f"最大级别 {max_z} 小于最小级别 {min_z}，退出。")
        sys.exit(1)

    if retry_failed:
        total = len(retry_list)
        # 补下载不重算范围：级别边界只用于预览页标注
        zs = [r["z"] for r in retry_list]
        min_z, max_z = min(zs), max(zs)
    else:
        total = 0
        for z in range(min_z, max_z + 1):
            x0, x1, y0, y1 = tile_range_for_bbox(bbox, z)
            total += (x1 - x0 + 1) * (y1 - y0 + 1)
    print(f"预计约 {total:,} 张瓦片（{min_z}–{max_z} 级）。")
    if total > 1_000_000 and not o.get("auto_yes"):
        if ask_yes("数量很大，确认继续？") != "y":
            print("已取消。")
            sys.exit(0)

    sinks = []
    if mode in ("mbtiles", "both"):
        sinks.append(MBTilesSink(db_path, ext, batch_size=o.get("batch", MB_BATCH),
                                 queue_mb=o.get("qmb", 64),
                                 queue_size=o.get("qsize", 8192)))
    if mode in ("files", "both"):
        sinks.append(FileSink(out_dir, ext))
    sink = sinks[0] if len(sinks) == 1 else MultiSink(sinks)
    if mode in ("mbtiles", "both"):
        print(f"  -> 瓦片写进 {os.path.basename(db_path)}（单文件，比几万个小文件快两个数量级）")

    stats = Stats()
    limiter = RateLimiter(o.get("rps", 0))
    aimd = Aimd(concurrency, start=min(16, concurrency))
    if o.get("rps", 0):
        print(f"  -> 全局限速：{o['rps']:.0f} 请求/秒")

    done = saved = skipped = failed = rejected = filled = 0
    tile_size = TILE_SIZE               # 0 = 还没测出来，拿第一张成功的图当样本
    interrupted = False
    t0 = time.time()
    ex = ThreadPoolExecutor(max_workers=concurrency)

    def gen_tasks():
        """逐张产出，不预先建百万条任务的列表（全球 18 级会直接把内存吃光）。"""
        if retry_list is not None:
            for r in retry_list:
                yield r["z"], r["x"], r["y"]
            return
        for z in range(min_z, max_z + 1):
            x0, x1, y0, y1 = tile_range_for_bbox(bbox, z)
            for x in range(x0, x1 + 1):
                for y in range(y0, y1 + 1):
                    yield z, x, y

    it = gen_tasks()
    pending = set()
    window = max(concurrency * WINDOW_FACTOR, concurrency + 1)
    remaining_failed = {(r["z"], r["x"], r["y"]): r for r in (retry_list or [])}

    def top_up():
        """补任务到当前自适应窗口大小。

        本地已经有的瓦片在这里就直接判掉，不提交、不发请求 —— 这是续传
        真正省时间的地方；以前是发完请求、拿到响应才判断要不要写。
        """
        nonlocal done, saved, skipped, filled
        while len(pending) < min(aimd.current() * WINDOW_FACTOR, window) and not _stop.is_set():
            try:
                z, x, y = next(it)
            except StopIteration:
                return
            if sink.contains(z, x, y):          # 本地已有，零请求
                skipped += 1
                done += 1
                continue
            if hasattr(sink, "fill_local") and sink.fill_local(z, x, y):
                filled += 1                     # 从另一种输出补齐，同样零请求
                saved += 1
                done += 1
                continue
            pending.add(ex.submit(fetch, tpl, z, x, y, subdomains, MAX_RETRIES,
                                  stats, aimd, limiter))

    last_report = [t0]
    recent = deque(maxlen=12)                   # (时间, done, 字节) 滑动窗口
    fatal = None
    try:
        top_up()
        while pending and fatal is None:
            # 带超时：窗口被 AIMD 调小后，主线程得及时看到新上限
            finished, pending = wait(pending, timeout=0.5, return_when=FIRST_COMPLETED)
            for fut in finished:
                try:
                    z, x, y, data, err = fut.result()
                except CancelledError:
                    continue
                except Exception as e:
                    failed += 1
                    done += 1
                    continue
                done += 1
                if data and is_image(data):
                    aimd.record(True)
                    try:
                        wrote = sink.put(z, x, y, data)
                    except Exception as e:
                        # 写入端挂掉（磁盘满 / 库锁死 / 权限），继续下就是白下
                        fatal = e
                        _stop.set()
                        break
                    if wrote:
                        saved += 1
                        remaining_failed.pop((z, x, y), None)
                        if not tile_size:               # 首个成功样本，读真实像素尺寸
                            sz = image_size(data)
                            if sz:
                                tile_size = sz[0]
                    else:
                        skipped += 1                    # 本地已有，跳过
                elif data:
                    rejected += 1                       # 200 但不是图片：错误页 / JSON
                elif err and err[0] == "404":
                    rejected += 1                       # 明确不存在，不算失败重试项
                elif err and err[0] not in ("stopped",):
                    failed += 1
                    aimd.record(err[0] != "429")
                    failed_log.add(z, x, y, err[0], err[1], MAX_RETRIES + 1)
                else:
                    failed += 1
            if fatal is None:
                top_up()
            now = time.time()
            if now - last_report[0] >= 1.0 or done == total:
                last_report[0] = now
                el = max(now - t0, 1e-9)
                snap = stats.snapshot()
                recent.append((now, done, snap["bytes"]))
                dt = now - recent[0][0]
                rate = (done - recent[0][1]) / dt if len(recent) > 1 and dt > 0 else done / el
                eta = (total - done) / rate if rate > 0 else 0
                mb = snap["bytes"] / el / 1048576.0
                qsize = 0
                qobj = getattr(sink, "q", None)
                if qobj is not None:
                    qsize = qobj.qsize()
                print(f"进度 {done}/{total}  写 {saved}  跳 {skipped}  败 {failed}  "
                      f"{rate:.0f} 张/秒 {mb:.2f} MB/s  "
                      f"并发 {aimd.current()}/{concurrency}  "
                      f"成功率 {snap['ok'] * 100 // max(snap['requests'], 1)}%  "
                      f"429:{snap['r429']} 重试 {snap['retries']}  "
                      f"p95 {snap['p95'] * 1000:.0f}ms  队列 {qsize}  "
                      f"剩余约 {eta:.0f}s")
    except KeyboardInterrupt:
        interrupted = True
        _stop.set()
        print("\n[中断] 收到 Ctrl+C，正在收工……（再按一次可强制退出）")
    finally:
        # 收尾顺序很重要：先把已经完成的 future 结果全部落盘，再取消没跑的。
        # 以前直接 cancel + shutdown，在途已完成的那批结果就随着 future 丢掉了。
        if interrupted:
            wrote, kept, bad, lost, sz = drain_pending(pending, sink)
            saved += wrote
            skipped += kept
            rejected += bad
            failed += lost
            done += wrote + kept + bad + lost
            if sz and not tile_size:
                tile_size = sz
        else:
            for f in list(pending):
                f.cancel()
        try:
            ex.shutdown(wait=True, cancel_futures=True)
        except KeyboardInterrupt:                       # 收工途中又按了一次
            print("\n[强制退出] 已下载的瓦片保留在输出目录，")
            print("           但仍排在写入队列里、还没提交的那部分可能丢失。")
            os._exit(130)
        try:
            sink.close(min_z=min_z, max_z=max_z, bbox=bbox, name=db_name, source=src_id)
        except Exception as e:
            print(f"  -> 收尾写库出错：{e}")
            if fatal is None:
                fatal = e

    if fatal is not None:
        # 写入端出问题时绝不打印「完成」，否则用户以为下好了
        print(f"\n[失败] 写入错误：{fatal}")
        print("        已停止下载；已完成的部分留在库里，重跑同一条命令会自动续传补齐。")
        sys.exit(1)

    # 补下载结束后，把仍然失败的记录写回去（成功的已在收到瓦片时移除）
    if retry_list is not None:
        left = [r for k, r in remaining_failed.items()]
        failed_log.rewrite(left)
        print(f"  -> 失败记录已更新：还剩 {len(left)} 条")

    elapsed = max(time.time() - t0, 1e-9)
    snap = stats.snapshot()
    tail = f"跳过 {skipped}，失败 {failed}"
    if filled:
        tail += f"，本地补齐 {filled}"
    if rejected:
        tail += f"，无内容(404/非图片) {rejected}"
    if snap["requests"]:
        tail += f"，请求 {snap['requests']}，429 {snap['r429']}，重试 {snap['retries']}"
    if interrupted:
        print(f"[已中断] 写入 {saved}，{tail}，进度 {done}/{total}，"
              f"耗时 {elapsed:.1f}s。输出：{os.path.abspath(out_dir)}")
    elif saved == 0 and (skipped + filled) >= total:
        print(f"无需下载：{total:,} 张瓦片本地都已存在，耗时 {elapsed:.1f}s，未发送任何瓦片请求。"
              f"输出：{os.path.abspath(out_dir)}")
    else:
        print(f"完成：写入 {saved}，{tail}，总 {total}，"
              f"耗时 {elapsed:.1f}s（{done / elapsed:.0f} 张/秒）。输出：{os.path.abspath(out_dir)}")

    if saved > 0:
        if not tile_size:
            tile_size = 256
            print("  -> 没读出瓦片像素尺寸，预览页按 256px 处理")
        else:
            print(f"  -> 瓦片像素尺寸：{tile_size}px")
        if mode in ("files", "both"):
            preview = write_preview(out_dir, ext, min_z, max_z, bbox, tile_size)
            print(f"散图预览页：{preview}（双击即可）")
        if mode in ("mbtiles", "both"):
            index_name = "index.html" if mode == "mbtiles" else "index_mbtiles.html"
            index, serve = write_mbtiles_preview(out_dir, db_path, ext, min_z, max_z,
                                                 bbox, tile_size, index_name)
            size_mb = os.path.getsize(db_path) / 1048576 if os.path.exists(db_path) else 0
            print(f"MBTiles：{db_path}（{size_mb:.1f} MB）")
            print(f"  预览：双击 {os.path.basename(serve)}，再开 http://127.0.0.1:8000/{index_name}")
            print("  也可以直接用 QGIS / GDAL 打开 .mbtiles")
        if interrupted:
            print("（按级别范围逐个下的话，前面级别的瓦片通常是完整的，可以直接看）")
    return {"saved": saved, "failed": failed, "skipped": skipped, "total": total}


# 配置文件里允许的字段（固定格式，拼错会报出来而不是静默忽略）
CONFIG_FIELDS = {
    "url": (str, "底图服务地址，含 {z}/{x}/{y}，可选 {s}"),
    "name": (str, "任务名，只用于日志"),
    "output": (str, "输出目录"),
    "bbox": (str, "minlon,minlat,maxlon,maxlat；不填=全球"),
    "min_zoom": (int, "最小级别"),
    "max_zoom": (int, "最大级别"),
    "workers": (int, "最大并发数（自适应窗口上限）"),
    "max_rps": (float, "每秒请求上限，0=不限"),
    "subdomains": (str, "子域，如 1,2,3"),
    "format": (str, "mbtiles / files / both"),
    "no_probe": (bool, "true 关闭级别探测"),
    "batch_size": (int, "MBTiles 每批事务行数"),
    "queue_size": (int, "MBTiles 写入队列条数上限"),
    "queue_mb": (int, "MBTiles 写入队列字节上限(MB)"),
    "retry_failed": (bool, "true 只补上次失败的瓦片"),
    "timeout": (float, "单请求超时(秒)"),
    "retries": (int, "失败重试次数"),
}
CONFIG_TOP_KEYS = {"defaults", "tasks"}

TEMPLATE_CFG = {
    "defaults": {
        "bbox": "73.5,18.0,135.1,53.6",
        "min_zoom": 0,
        "max_zoom": 19,
        "workers": 16,
        "max_rps": 10,
        "format": "mbtiles",
    },
    "tasks": [
        {"name": "任务A", "url": "https://example.com/a?img=bc0007-{z}-{x}-{y}",
         "output": "F:/tiles/bc0007"},
        {"name": "任务B", "url": "https://example.com/a?img=bc0008-{z}-{x}-{y}",
         "output": "F:/tiles/bc0008"},
    ],
}


def _check_fields(obj, where, errs, warns):
    for k, v in obj.items():
        if k not in CONFIG_FIELDS:
            warns.append(f"{where}.{k} 不认识，已忽略（拼写检查一下？）")
            continue
        if v is None:
            continue
        typ = CONFIG_FIELDS[k][0]
        if typ is bool:
            if not isinstance(v, bool):
                errs.append(f"{where}.{k} 应为 true/false，实际 {v!r}")
        elif typ is int:
            if isinstance(v, bool) or not isinstance(v, int):
                try:
                    int(v)
                except Exception:
                    errs.append(f"{where}.{k} 应为整数，实际 {v!r}")
        elif typ is float:
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                try:
                    float(v)
                except Exception:
                    errs.append(f"{where}.{k} 应为数字，实际 {v!r}")
        elif not isinstance(v, str):
            errs.append(f"{where}.{k} 应为字符串，实际 {v!r}")


def validate_config(cfg, require_url=True):
    """检查 JSON 配置的固定格式。返回 (warnings, errors)；有 errors 就不要跑。

    两种形态：
      1) 单任务：顶层直接放字段（url 必填，除非命令行给了 --url）
      2) 批量：{"defaults": {...}, "tasks": [{...}, ...]}，每项 url 必填
    """
    warns, errs = [], []
    if not isinstance(cfg, dict):
        return warns, ["顶层必须是 JSON 对象"]
    if "tasks" in cfg:
        if not isinstance(cfg["tasks"], list) or not cfg["tasks"]:
            errs.append("tasks 必须是非空数组")
        for k in cfg:
            if k not in CONFIG_TOP_KEYS:
                warns.append(f"顶层未知字段：{k}")
        defaults = cfg.get("defaults") or {}
        if not isinstance(defaults, dict):
            errs.append("defaults 必须是对象")
            defaults = {}
        else:
            _check_fields(defaults, "defaults", errs, warns)
        for i, t in enumerate(cfg.get("tasks") or []):
            where = f"tasks[{i}]"
            if not isinstance(t, dict):
                errs.append(f"{where} 必须是对象")
                continue
            _check_fields(t, where, errs, warns)
            if not t.get("url") and not defaults.get("url"):
                errs.append(f"{where} 缺少 url")
    else:
        _check_fields(cfg, "顶层", errs, warns)
        if require_url and not cfg.get("url"):
            errs.append("缺少 url（或者用 {\"defaults\":…, \"tasks\":[…]} 批量格式）")
    return warns, errs


def _batch_options(job):
    """把批量任务的一个对象转成 _run_download 要的字典。"""
    bbox_s = str(job.get("bbox", "") or "")
    bbox = None
    if bbox_s:
        try:
            bbox = tuple(float(v) for v in bbox_s.split(","))
            if len(bbox) != 4:
                bbox = None
        except Exception:
            bbox = None
    mode = str(job.get("format", OUTPUT_MODE)).strip().lower()
    if mode not in ("mbtiles", "files", "both"):
        mode = OUTPUT_MODE
    return {
        "url": job["url"],
        "max_z": int(job.get("max_zoom", 18)),
        "min_z": int(job.get("min_zoom", 0)),
        "subs": parse_subdomains(str(job.get("subdomains", ""))),
        "workers": int(job.get("workers", CONCURRENCY)),
        "out": str(job.get("output", ".")),
        "mode": mode,
        "bbox": bbox,
        "rps": float(job.get("max_rps", 0)),
        "probe": PROBE_ENABLED and not bool(job.get("no_probe", False)),
        "batch": int(job.get("batch_size", MB_BATCH)),
        "qsize": int(job.get("queue_size", 8192)),
        "qmb": int(job.get("queue_mb", 64)),
        "retry_failed": bool(job.get("retry_failed", False)),
        "auto_yes": True,                 # 配置文件写明了就是授权，不再问确认
    }


def run_batch(cfg):
    """批量模式：配置文件里的 tasks 数组，一个进程顺序跑完。

    每个任务自己的输出目录、自己的线程池和限速器（不共享并发预算），
    单个任务失败不影响后面的，最后汇总；有失败则退出码 1。
    """
    tasks = cfg.get("tasks") or []
    if not isinstance(tasks, list) or not tasks:
        print("配置文件里 tasks 为空。")
        sys.exit(1)
    defaults = cfg.get("defaults") or {}
    print(f"=== 批量任务：{len(tasks)} 个 ===")
    ok = 0
    bad = []
    for i, t in enumerate(tasks, 1):
        job = dict(defaults)
        job.update(t or {})
        name = job.get("name") or f"task{i}"
        if not job.get("url"):
            bad.append((name, "缺少 url"))
            continue
        print(f"\n[{i}/{len(tasks)}] {name}")
        try:
            res = _run_download(_batch_options(job)) or {}
            if res.get("failed", 0) > 0 and res.get("saved", 0) == 0:
                bad.append((name, f"全部失败（{res['failed']} 张）"))
            else:
                ok += 1
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else 1
            if code == 0:
                ok += 1               # 被确认取消不算失败
            else:
                bad.append((name, f"退出码 {code}"))
        except Exception as e:
            bad.append((name, f"{type(e).__name__}: {e}"))
    print(f"\n=== 批量结束：成功 {ok}/{len(tasks)} ===")
    for name, why in bad:
        print(f"  - {name}：{why}")
    if bad:
        sys.exit(1)


def main():
    argv = sys.argv[1:]
    # 打包后预览用：聆境瓦片下载器.exe --serve <输出目录> [--port 8000]
    if "--serve" in argv:
        i = argv.index("--serve")
        target = argv[i + 1] if len(argv) > i + 1 else "."
        port = 8000
        if "--port" in argv:
            j = argv.index("--port")
            port = int(argv[j + 1]) if len(argv) > j + 1 else port
        serve_mbtiles(target, port)
        return

    args = build_parser().parse_args(argv)

    if args.write_config:
        with open(args.write_config, "w", encoding="utf-8") as f:
            json.dump(TEMPLATE_CFG, f, ensure_ascii=False, indent=2)
            f.write("\n")
        print(f"已写入示例配置：{args.write_config}")
        print("改完 url / output / bbox 后这样跑：tile-download --config " + args.write_config)
        return

    cfg = {}
    if args.config:
        try:
            with open(args.config, encoding="utf-8") as f:
                cfg = json.load(f)
        except FileNotFoundError:
            print(f"找不到配置文件：{args.config}")
            sys.exit(1)
        except json.JSONDecodeError as e:
            print(f"配置文件不是合法 JSON：{e}")
            sys.exit(1)
        warns, errs = validate_config(cfg, require_url=not bool(args.url))
        for w in warns:
            print(f"  ! {w}")
        if errs:
            for e in errs:
                print(f"  x {e}")
            print("配置有误，已退出。")
            sys.exit(1)

    global MAX_RETRIES, TIMEOUT
    if args.retries is not None:
        MAX_RETRIES = args.retries
    if args.timeout is not None:
        TIMEOUT = args.timeout

    if args.benchmark:
        run_benchmark()
        return

    # 批量：配置文件带 tasks 数组、又没给单任务 --url
    if args.url is None and isinstance(cfg.get("tasks"), list):
        run_batch(cfg)
        return

    interactive = args.url is None and not cfg.get("url")

    def pick(cli_val, key, default):
        if cli_val is not None:
            return cli_val
        return cfg.get(key, default)

    print("=== 聆境瓦片下载器 ===")
    print("（运行中按 Ctrl+C 可随时中断，已下载的瓦片会保留）")

    if interactive:
        url = input_line("底图服务地址（含 {z}/{x}/{y}，可选 {s}）: ")
        if not url:
            print("地址不能为空，退出。")
            sys.exit(1)
        max_z = int(ask("最大级别", "18"))
        min_z = int(ask("最小级别", "0"))
        subs_text = input_line('子域（可选）格式 ["1","2","3"] 或 1,2,3，回车=默认: ')
        concurrency = int(ask("并发线程数", str(CONCURRENCY)))
        out_dir = ask("输出目录", ".")
        mode = ask("输出格式 mbtiles/files/both", OUTPUT_MODE).strip().lower()
        bbox_str = input_line("裁剪范围 经纬度(minlon,minlat,maxlon,maxlat)，回车=全球: ")
        probe = PROBE_ENABLED and not args.no_probe
    else:
        url = args.url or cfg.get("url")
        max_z = int(pick(args.max_zoom, "max_zoom", 18))
        min_z = int(pick(args.min_zoom, "min_zoom", 0))
        subs_text = str(pick(args.subdomains, "subdomains", ""))
        concurrency = int(pick(args.workers, "workers", CONCURRENCY))
        out_dir = str(pick(args.output, "output", "."))
        mode = str(pick(args.format, "format", OUTPUT_MODE)).strip().lower()
        bbox_str = str(pick(args.bbox, "bbox", "") or "")
        probe = PROBE_ENABLED and not args.no_probe and not cfg.get("no_probe")

    subdomains = parse_subdomains(subs_text)
    if mode not in ("mbtiles", "files", "both"):
        print(f"  -> 不认识「{mode}」，按 {OUTPUT_MODE} 处理")
        mode = OUTPUT_MODE

    bbox = None
    if bbox_str:
        try:
            bbox = tuple(float(v) for v in bbox_str.split(","))
            if len(bbox) != 4:
                raise ValueError
        except Exception:
            print("范围格式错误，按全球处理。")
            bbox = None

    _run_download({
        "url": url, "max_z": max_z, "min_z": min_z, "subs": subdomains,
        "workers": concurrency, "out": out_dir, "mode": mode, "bbox": bbox,
        "rps": args.max_rps, "probe": probe,
        "batch": args.batch_size, "qsize": args.queue_size, "qmb": args.queue_mb,
        "retry_failed": args.retry_failed,
    })


def _hold_console():
    """双击 exe 时，跑完窗口会立刻关掉，看起来就像闪退。

    只在「打包后的可执行文件 + 真实控制台」时停一下；
    管道、重定向、脚本调用都不会卡住。
    """
    if not getattr(sys, "frozen", False):
        return
    try:
        if not (sys.stdin and sys.stdin.isatty()):
            return
    except Exception:
        return
    try:
        input("\n按回车键退出…")
    except (EOFError, KeyboardInterrupt):
        pass


if __name__ == "__main__":
    code = 0
    try:
        main()
    except KeyboardInterrupt:                           # 输入阶段或收尾阶段被中断
        print("\n已取消。")
        code = 130
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
    except Exception:
        tb = traceback.format_exc()
        print(tb)
        # 窗口一关就看不到报错了，落一份文件，方便回头查
        try:
            base = (os.path.dirname(os.path.abspath(sys.executable))
                    if getattr(sys, "frozen", False)
                    else os.path.dirname(os.path.abspath(__file__)))
            log = os.path.join(base, "crash.log")
            with open(log, "a", encoding="utf-8") as f:
                f.write(time.strftime("[%Y-%m-%d %H:%M:%S]\n") + tb + "\n")
            print(f"（错误详情已写入 {log}）")
        except Exception:
            pass
        code = 1
    _hold_console()
    sys.exit(code)
