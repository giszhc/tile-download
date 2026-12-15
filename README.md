# 聆境瓦片下载器

官网：<https://giszhc.github.io/tile-download/>

交互式下载 XYZ 瓦片底图，内置防反爬，速度接近浏览器。纯标准库、零依赖，也提供免安装的独立可执行文件。

下载前会自动探测服务**真正**支持的级别（填大了不会白爬），产物默认是 MBTiles 单文件——几十万张也不会卡在几万个零碎文件上。

## 下载使用

到 [Releases](https://github.com/giszhc/tile-download/releases) 页面按系统下载，解压即用：

| 系统 | 压缩包 | 怎么跑 |
|---|---|---|
| Windows | `tile-download-windows-x64.zip` | 双击 `聆境瓦片下载器.exe` |
| Linux | `tile-download-linux-x64.tar.gz` | `bash run.sh` |
| macOS（Apple Silicon） | `tile-download-macos-arm64.tar.gz` | `bash run.sh` |
| macOS（Intel） | `tile-download-macos-x64.tar.gz` | `bash run.sh` |

不用装 Python。压缩包里是 `聆境瓦片下载器` 可执行文件 + 启动脚本（`run.bat` / `run.sh`）+ 本说明，**不含 `.py`**——源码在仓库里，要改代码看下一节。

macOS 第一次打开若提示「无法验证开发者」，`run.sh` 会自动去掉下载隔离标记；不行就手动执行 `xattr -d com.apple.quarantine 聆境瓦片下载器`。

## 从源码运行

需要 Python ≥ 3.10，不需要装任何包：

```bash
python tile_download.py
```

`run.bat` / `run.sh` 是发布包里的启动脚本，找同目录的可执行文件来跑。源码运行不需要它们，直接 `python tile_download.py` 即可。

也可以用 uv 跑：

```bash
uv run tile_download.py
```

## 中断与续传

运行中随时按 `Ctrl+C`：

- 立刻停止发起新请求
- **已经拿到、但还没写完的那批会先落盘**，然后才退出
- 收尾途中再按一次 `Ctrl+C` 强制退出，但会提示「排队中未提交的部分可能丢失」
- 重跑同一条命令会从断点继续：**本地已有的瓦片一个请求都不发**

三种输出都支持续传：

| 模式 | 判断依据 |
|---|---|
| `mbtiles` | 库里的瓦片索引，启动时读进内存 |
| `files` | 文件存在且文件头是真图片（半截文件不算） |
| `both` | 两边都有才跳过；缺一边时从另一边本地补齐，不发网络请求 |

实测（1365 张，本地服务）：完整续传 9.14 s / 1365 请求 → **0.30 s / 0 请求**。详见 [BENCHMARK.md](BENCHMARK.md)。

> 同一个输出目录只放一个数据源。库里会记录数据源指纹，换个地址用同一目录时会提示，避免两套瓦片混进一个库。

## 交互输入

运行后依次提示，直接回车使用默认值。

| 提示 | 说明 | 默认 |
|------|------|------|
| 底图服务地址 | 必填，含 `{z}/{x}/{y}`，可含 `{s}` | — |
| 最大级别 | 爬到哪一级 | 18 |
| 最小级别 | 从哪一级开始 | 0 |
| 子域（可选） | `["1","2","3"]`、`1,2,3`、`[1,2,3]` 均可 | `["a","b","c"]` |
| 并发线程数 | 调大更快，也更容易被限流 | 16 |
| 输出目录 | 瓦片保存位置 | 当前目录 |
| 输出格式 | `mbtiles` / `files` / `both` | mbtiles |
| 裁剪范围 | `minlon,minlat,maxlon,maxlat` | 回车=全球 |

## 自动对齐级别

填的「最大级别」比服务实际支持的大，是很常见的坑：很多底图服务**对超范围级别不报错**，照样回 `200` + 一张空白占位图。照着你填的 19 级硬爬，后面几级全是白跑——瓦片数量每级涨 4 倍，19 级是 12 级的 16384 倍。

所以下载前会自动探测一次：

- 每级取若干张互不相同的瓦片，比内容（不是状态码）
- 同级内容全同、且和更高一级是同一张图 → 服务在拿占位图糊弄，该级跳过
- 同级内容全同、但和更高一级不同 → 这是区域内合法的空白瓦片（海域 / 无测绘数据），级别本身可用
- 判不出来就保持原值，宁可多下几级，也不误砍真有数据的级别

实测：某服务填 19 级，探测后自动降到 12 级，任务数从 12 万张降到 32 张。

探测本身只发几十个请求，几秒完成。不想探测就在常量里关掉：

```python
PROBE_ENABLED = False   # 关掉自动探测，完全按填的级别下
```

也可以设环境变量 `TILE_PROBE=0`（CI、脚本里用这个更方便）。已有库记过级别时，重跑会直接沿用，不再探测。

## 测试

```bash
python -m unittest tests.test_p0 -v      # P0 验收：续传零请求、写入异常不死锁、中断不丢数据
python benchmarks/bench_resume.py        # 续传性能对比（打本地服务，不碰公共地图）
```

测试用本地 `ThreadingHTTPServer` 造可控服务（可配 404 / 429 / 无效内容 / 延迟），不对外发压测请求。

## 输出格式

三种模式，运行时第 7 个提示选：

| 模式 | 产物 | 适合 |
|---|---|---|
| `mbtiles`（默认） | 单文件 `<目录名>.mbtiles` | 几十万张以上，或要 QGIS / GDAL 直接用 |
| `files` | `z/x/y.png` 散图目录 | 要直接读图片文件、自己写瓦片服务 |
| `both` | 两个都出 | 想同时要单文件和散图 |

**为什么默认 MBTiles**：Windows（NTFS）写小文件实测只有约 300 张/秒，几十万张就是硬瓶颈；写进 SQLite 单文件实测 6 万张/秒，快两个数量级，也不会再出现「几十万个小文件挪不动、备份慢、杀软扫到卡死」。

MBTiles 是 GIS 通用格式，QGIS、GDAL、Mapbox 工具链都直接认。行号用的是 TMS（`2^z-1-y`），内部已转换好，不用管。

## 地址模板变量

| 变量 | 含义 |
|------|------|
| `{z}` | 级别 |
| `{x}` | 列号 |
| `{y}` | 行号 |
| `{s}` | 子域，每个线程固定取列表里的一个（轮询分配） |

## 命令行模式（非交互）

带 `--url` 就是全自动，不带就走交互模式。

```bash
python tile_download.py --url "https://tile.openstreetmap.org/{z}/{x}/{y}.png" \
  --min-zoom 5 --max-zoom 12 --bbox 120.9,23.4,121.1,23.6 \
  --workers 32 --output ./osm --format mbtiles --no-probe
```

| 参数 | 说明 |
|---|---|
| `--url` | 底图服务地址（给了就非交互） |
| `--min-zoom` / `--max-zoom` | 级别范围 |
| `--bbox` | `minlon,minlat,maxlon,maxlat` |
| `--workers` | 最大并发数（也是自适应窗口的上限） |
| `--max-rps` | 全局每秒请求上限，0 不限（重试请求也算） |
| `--output` / `--format` | 输出目录、`mbtiles`/`files`/`both` |
| `--batch-size` / `--queue-size` / `--queue-mb` | MBTiles 写入参数 |
| `--timeout` / `--retries` | 单请求超时、重试次数 |
| `--retry-failed` | 只补下载上次失败的瓦片 |
| `--no-probe` | 关闭级别探测 |
| `--config task.json` | JSON 配置，命令行参数优先 |
| `--benchmark` | 本地跑一遍基准后退出 |

配置文件长这样：

```json
{
  "url": "https://example.com/{z}/{x}/{y}.png",
  "min_zoom": 5,
  "max_zoom": 12,
  "bbox": "120.9,23.4,121.1,23.6",
  "workers": 32,
  "max_rps": 20,
  "format": "mbtiles",
  "output": "./tiles"
}
```

## 自适应并发与限速

并发不是越高越好。脚本在 `--workers` 之内自己调：

- 稳定时慢慢加（加性增长，+1）
- 遇到 429 直接减半，并触发**全局冷却**（所有线程一起等，不是各自重试打成风暴）
- 429 优先遵守 `Retry-After`
- 5xx 小幅收缩
- 想硬控就加 `--max-rps`，令牌桶限制全部请求，重试也走它

进度行会显示当前生效的并发：

```
进度 3864/185225  写 3864  跳 0  败 0  26 张/秒 0.05 MB/s  并发 12/32  成功率 99%  429:2 重试 5  p95 480ms  队列 120  剩余约 7000s
```

## 失败瓦片补下载

3xx 重定向、5xx、429、超时、网络错误、空响应 这些会记进 `输出目录/failed_tiles.jsonl`：

```json
{"z": 12, "x": 3424, "y": 1771, "source": "a1b2c3d4", "kind": "503", "detail": "server error 503", "attempts": 4, "time": "..."}
```

补下载：

```bash
python tile_download.py --url "..." --output ./tiles --retry-failed
```

只处理可重试的失败项，成功后从记录里删除，下次不会重复补。404 不算失败（服务本来就没有这张），直接跳过。

## 批量任务

多个地址要一起下载，写进一个配置文件，一个进程顺序跑完：

```json
{
  "defaults": {
    "bbox": "96.101,18.082,129.061,45.125",
    "max_zoom": 19,
    "workers": 32,
    "max_rps": 10
  },
  "tasks": [
    {"name": "bc0007", "url": "https://example.com/a?img=bc0007-{z}-{x}-{y}", "output": "F:/tiles/bc0007"},
    {"name": "bc0008", "url": "https://example.com/a?img=bc0008-{z}-{x}-{y}", "output": "F:/tiles/bc0008"}
  ]
}
```

```bash
python tile_download.py --config tasks.json
```

- `defaults` 是公共参数，`tasks` 每项里的同名字段覆盖它
- 每个任务有自己的输出目录、线程池、限速器，互不干扰
- 单个任务失败（连不上、全部失败、写库出错）不影响后面的，最后汇总；有失败则退出码 1
- 约定：批量任务不再问「数量很大，确认继续」—— 配置写明了就是授权
- 每个任务可写：`url` / `output` / `name` / `bbox` / `min_zoom` / `max_zoom` / `workers` / `max_rps` / `subdomains` / `format` / `no_probe` / `batch_size` / `queue_size` / `queue_mb`

> 各任务的并发预算不共享：默认 2 个任务各 32 并发，等于对服务端 64。同一个服务尽量只留一个任务，或把每个任务的 `workers` 调低。

**不想升级也可以**：用命令行循环逐个调用即可（每个任务一个不同输出目录）。

```bat
for %u in (bc0007 bc0008 bc0009) do 聆境瓦片下载器.exe --url "https://example.com/a?img=%u-{z}-{x}-{y}" --bbox 96.101,18.082,129.061,45.125 --output F:\tiles\%u
```

## 输出结构

`mbtiles` 模式（默认）：

```
输出目录/
  <目录名>.mbtiles      ← 瓦片全在这个单文件里
  index.html            ← 预览页
  preview.cmd           ← Windows 双击起预览（免 Python）
  preview.command       ← macOS / Linux 等效脚本
```

`files` 模式：

```
输出目录/
  index.html            ← 下载完自动生成的 Leaflet 预览页
  10/
    843/
      388.png
```

即 `输出目录/z/x/y.png`。`both` 模式两者都有，预览页是 `index.html`（散图）和 `index_mbtiles.html`。

## 预览

下载完成后自动在输出根目录生成 `index.html`（Leaflet，CDN 引入，轻量）。

- 起点自动对准你裁剪范围的中心，右上角实时显示**当前地图级别**
- **自动识别瓦片像素尺寸**：按下载到的第一张图读出真实边长（256 / 512 / 128 都行），512 的高清瓦片不会错位，实测尺寸写在左下角信息条里
- 拖动缩放可逐级查看，范围外瓦片显示为空白

**`files` 模式**：双击 `index.html` 即可看。若瓦片加载不出来（浏览器 `file://` 限制），在输出目录起个静态服务：

```bash
cd 输出目录
python -m http.server 8000
# 浏览器访问 http://localhost:8000
```

**`mbtiles` 模式**：单文件数据库浏览器没法直接读，所以会自动生成双击启动脚本：

| 系统 | 双击 | 或手动 |
|---|---|---|
| Windows | `preview.cmd` | `聆境瓦片下载器.exe --serve 输出目录` |
| macOS / Linux | `preview.command` | `./聆境瓦片下载器 --serve 输出目录` |

起来后打开 <http://127.0.0.1:8000/index.html>。8000 被占用会自动往后试到 8009。

> 预览页从 CDN 加载 Leaflet，需要联网。想完全不联网，用 QGIS 把 `.mbtiles` 拖进去看。

> 启动脚本里写的是打包那个可执行文件的绝对路径。把输出目录拷到别的机器上，双击会失效，用上面「或手动」那行跑一次即可。

## 示例

### 高德影像

```
底图服务地址: https://webst0{s}.is.autonavi.com/appmaptile?style=6&x={x}&y={y}&z={z}
最大级别 [18]: 12
最小级别 [0]:
子域（可选）: ["1","2","3","4"]
并发线程数 [16]:
输出目录 [.]: F:\tiles\gaode
裁剪范围: 116.2,39.7,116.6,40.1
```

`style=6` 影像图，`style=7` 矢量图；`{s}` 为纯数字。

### OpenStreetMap

```
底图服务地址: https://tile.openstreetmap.org/{z}/{x}/{y}.png
最大级别 [18]: 10
输出目录 [.]: F:\tiles\osm
裁剪范围: 116.2,39.7,116.6,40.1
```

## 速度

实测（本地 HTTP 服务，400 张瓦片）：

| 配置 | 吞吐 |
|------|------|
| 旧：4 线程 + 0.3~0.9s 延时 + 每请求新建连接 | 6.6 张/秒 |
| 现：16 线程 + 0.02~0.08s 抖动 + 连接复用 | 295 张/秒 |

慢的根因不是 Python：

- 每次请求固定睡 0.3~0.9s，4 线程 → 上限约 6.7 张/秒，与网络无关
- 每张瓦片重新走一次 TCP + TLS 握手，浏览器是复用连接的

现在每线程持有一条 keep-alive 长连接，只保留轻微抖动打散节奏，想更快就把「并发线程数」往上加。

写盘这一段也常被忽略，本机实测：

| 输出方式 | 吞吐 |
|---|---|
| 目录树小文件（NTFS） | 325 张/秒 |
| MBTiles 单文件（sqlite3） | **60,301 张/秒** |

这就是默认输出 MBTiles 的原因。反过来说，如果你的瓶颈在网络上（外网底图基本都是），换语言、换运行时都没意义——就是在等对端。

## 防反爬策略

- 随机 User-Agent 池
- 随机 Referer
- 请求前随机抖动，避免整齐脉冲
- 线程级固定子域，`{s}` 天然分散到多台服务器
- 失败指数退避重试，429 单独长退避
- 并发上限可调，别把线程数开到被限流的程度

参数在脚本顶部常量区：

```python
CONCURRENCY = 16     # 默认并发线程数（运行时还可再输入覆盖）
DELAY_MIN = 0.02     # 请求前随机抖动下限(秒)
DELAY_MAX = 0.08     # 上限
MAX_RETRIES = 3      # 单瓦片最大重试次数
TIMEOUT = 20         # 单请求超时(秒)
```

## 使用代理

脚本自动读取环境变量代理（`HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY`），https 走 CONNECT 隧道，http 走绝对 URI。

本地和局域网地址不走代理：`localhost` / `127.0.0.1` / `::1` / `*.local` 一律直连，系统绕过列表（`no_proxy`）里的主机同样直连——自建或内网瓦片服务属于这种情况。

```bash
# Windows CMD
set HTTPS_PROXY=http://127.0.0.1:7890
python tile_download.py

# Git Bash / Linux / macOS
export HTTPS_PROXY=http://127.0.0.1:7890
python tile_download.py
```

若代理影响了访问国内底图，清掉变量即可：

```bash
set HTTPS_PROXY=
# 或
unset HTTPS_PROXY
```

## 自己打包

Windows 单文件 exe：

```bash
pip install pyinstaller
pyinstaller --onefile --console --clean --noconfirm \
  --name "聆境瓦片下载器" \
  --distpath dist --workpath build --specpath build \
  tile_download.py
```

产物在 `dist/聆境瓦片下载器.exe`（约 10 MB，已内嵌 Python 运行时和 sqlite3）。

打包时排掉用不到的标准库（`tkinter`、`unittest`、`setuptools`、`multiprocessing` 等）能再省 10% 左右；Linux / macOS 额外加 `--strip` 去掉符号表。CI 里的完整参数可以直接抄。

四个平台的正式发布包由 GitHub Actions 构建：给仓库推一个 `v*` 标签，或在 Actions 页面手动触发 `Release` 工作流并填版本号，会自动编译并发布到 Releases。

| 平台 | runner | 产物 |
|---|---|---|
| Windows x64 | `windows-latest` | `tile-download-windows-x64.zip` |
| Linux x64 | `ubuntu-latest` | `tile-download-linux-x64.tar.gz` |
| macOS Apple Silicon | `macos-latest` | `tile-download-macos-arm64.tar.gz` |
| macOS Intel | `macos-15-intel` | `tile-download-macos-x64.tar.gz` |

> Intel 用 `macos-15-intel`，别用 `macos-13`——它 2025-12-04 就退役了，写了会一直排队不报错。PyInstaller 不能交叉编译 macOS，所以两个架构必须各跑一个 runner。

## 注意

- 不填裁剪范围 = 全球，高倍级瓦片数量爆炸（18 级全球约数百亿张），脚本会在预估超过 100 万张时二次确认，建议始终填写裁剪范围。
- 并发开太高会被目标服务限流甚至封 IP，遇到大量 429 就降并发。
- Windows 版 exe 由 PyInstaller 打包，个别杀软会误报，放行即可；不放心就用源码跑。
- macOS 提供两个构建：**Apple Silicon 用 `macos-arm64` 包，Intel Mac 用 `macos-x64` 包**，下错了会提示架构不符。若提示「无法验证开发者」，`run.sh` 会自动去掉隔离标记，不行就手动执行 `xattr -d com.apple.quarantine 聆境瓦片下载器`。
- Linux 版在较新的发行版上构建，老系统（如 CentOS 7）可能因 glibc 版本报错，这类情况用源码跑。
- 请遵守目标服务的服务条款与版权要求，勿用于商业分发未授权数据。
