**聆境瓦片下载器** —— 交互式下载 XYZ 瓦片底图，纯标准库、零依赖。下载前先探明服务实际支持到第几级，产物默认存成 MBTiles 单文件，下载完自带离线预览。

这一版重点在**续传不浪费请求、写入异常不卡死、并发自己会收着来**。

## 下载

程序名统一为 **聆境瓦片下载器**：包内可执行文件是 `聆境瓦片下载器.exe`（macOS/Linux 无扩展名）。

程序名统一为 **聆境瓦片下载器**：包内可执行文件是 `聆境瓦片下载器.exe`（macOS/Linux 无扩展名）。

| 系统 | 文件 | 怎么用 |
|---|---|---|
| Windows x64 | `tile-download-windows-x64.zip` | 解压后双击 `聆境瓦片下载器.exe` |
| Linux x64 | `tile-download-linux-x64.tar.gz` | 解压后执行 `bash run.sh` |
| macOS Apple Silicon | `tile-download-macos-arm64.tar.gz` | 解压后执行 `bash run.sh` |
| macOS Intel | `tile-download-macos-x64.tar.gz` | 解压后执行 `bash run.sh` |

压缩包里是独立可执行文件 + 启动脚本（`run.bat` / `run.sh`）+ 本说明，**不含 `.py` 源码**（源码在仓库里）。**不用装 Python。**

macOS 两个架构别下错：M 系列芯片用 `arm64`，Intel Mac 用 `x64`。首次打开若提示「无法验证开发者」，`run.sh` 会尝试去掉隔离标记，不行就手动 `xattr -d com.apple.quarantine tile-download`。

## 本版新增

**包内说明换成简短使用版。** 以前压缩包里放的是仓库的完整 README（面向开发，长且绕）。现在包里的 `README.md` 只有一页：怎么跑、8 个提示怎么填、下完怎么看、中断了怎么办、注意事项、进阶可选。完整文档留在仓库和官网。

**发布包去掉 `tile_download.py`。** 以前压缩包里除了可执行文件还塞源码，靠启动脚本在找不到 exe 时退回 `python` 运行——面向不装 Python 的用户，这个兜底没用。现在包里只有可执行文件、启动脚本和说明。启动脚本也简化成只找同目录可执行文件，找不到就提示重新下载。

**断点续传不再发请求。** 以前是拿到响应才判断瓦片是不是已经存在，请求都发出去了。现在提交任务之前就判掉：本地已有的瓦片直接跳过，一个网络请求都不发。`both` 模式缺一侧时从另一侧本地补齐，同样不联网。

实测 1365 张：完整续传 9.14 s / 1365 请求 → **0.30 s / 0 请求**；删掉 5% 后重跑只补那 68 张。

**写入异常不再死锁。** 写入线程挂掉会置位标志，主线程不再往死队列里塞；队列满时有限等待、定期检查；`close` 有 30 秒上限。磁盘满、库被锁、权限不足都会明确报错并以非零码退出，不会打印误导性的「完成」。`synchronous` 默认改成 NORMAL（原来的 OFF 有数据库损坏风险）。

**Ctrl+C 不丢数据。** 先把手头已经拿到、还没写完的那批落盘，再取消没跑的。以前直接 cancel + shutdown，那批结果就跟着 Future 丢了。

**自适应并发 + 全局限速。** 并发在 `--workers` 以内自己调：稳定时慢慢加，遇到 429 直接减半并触发全局冷却（所有线程一起等，不是各自重试打成风暴），429 优先遵守 `Retry-After`。想硬控就 `--max-rps`，令牌桶管所有请求，重试也算。

**失败瓦片可补下载。** 5xx / 429 / 超时 / 网络错误 / 空响应 记进 `failed_tiles.jsonl`，`--retry-failed` 只补这几张；成功后自动从记录里去掉。404 不算失败。

**非交互 CLI。** 带 `--url` 就全自动，参数齐全（`--min-zoom/--max-zoom/--bbox/--workers/--max-rps/--format/--batch-size/--queue-mb/--timeout/--retries/--no-probe/--retry-failed`），还支持 `--config task.json` 把任务存下来重复跑。

**进度行多了指标**：网络速率 MB/s、当前生效并发、HTTP 成功率、429 次数、重试次数、p95 响应时间、写入队列长度、ETA 改用滑动窗口估算（启动阶段和跳过阶段不会把 ETA 拉歪）。

**HTTP 细节**：支持 3xx 重定向（相对 Location 也认）、响应体上限 32MB、区分超时/网络/HTTP 错误/无效图片、重试次数用完不再白睡一轮。

**大库索引分段**：存量超过 100 万张时按级别分段加载索引，不把几千万个坐标常驻内存。

**批量任务**：配置文件里写 `tasks` 数组 + 公共的 `defaults`，一个进程顺序跑完多个地址，每个任务独立输出目录、独立线程池和限速器。单个失败不影响后面的，最后汇总，有失败退出码 1。示例见 README。

## 上一版已有（v1.1.x）

- 级别自动探测：填的「最大级别」超出服务能力会自动降下来，占位图不会被当成真数据
- 默认输出 MBTiles（写盘比小文件快两个数量级）；`mbtiles` / `files` / `both` 三种模式
- 预览不用 Python：生成 `preview.cmd` / `preview.command` 双击即用
- macOS 提供 Apple Silicon 与 Intel 两个构建
- 双击运行结束会停一次回车；崩溃写 `crash.log`；不填范围时跳过探测不误判

## 主要特性

- **快**：每线程一条 keep-alive 长连接，并发自适应。本地 1365 张实测 313 张/秒（16 并发）
- **防反爬**：随机 User-Agent / Referer、请求抖动打散脉冲、子域按线程分散、错误分类退避
- **通用**：任何标准 `{z}/{x}/{y}` 切片服务都能用，支持 `{s}` 子域，例如高德影像
  `https://webst0{s}.is.autonavi.com/appmaptile?style=6&x={x}&y={y}&z={z}`
- **支持代理**：自动读 `HTTP_PROXY` / `HTTPS_PROXY`，https 走 CONNECT 隧道；本地 / 内网地址自动直连
- **随时中断**：`Ctrl+C` 立刻停止发起新请求，已拿到的瓦片先落盘再退出
- **自带预览页**：Leaflet 单页，起点对准裁剪范围中心，右上角实时显示当前级别，自动识别瓦片像素尺寸（256 / 512 / 128）
- **防误操作**：预估超过 100 万张时二次确认

## 快速开始（交互模式）

运行后依次提示，直接回车用默认值：

```
底图服务地址（含 {z}/{x}/{y}，可选 {s}）: https://webst0{s}.is.autonavi.com/appmaptile?style=6&x={x}&y={y}&z={z}
最大级别 [18]: 19
最小级别 [0]:
子域（可选）格式 ["1","2","3"] 或 1,2,3，回车=默认: ["1","2","3","4"]
并发线程数 [16]:
输出目录 [.]: F:\tiles\gaode
输出格式 mbtiles/files/both [mbtiles]:
裁剪范围 经纬度(minlon,minlat,maxlon,maxlat)，回车=全球: 116.2,39.7,116.6,40.1
```

## 快速开始（命令行）

```bash
python tile_download.py --url "https://example.com/{z}/{x}/{y}.png" \
  --min-zoom 5 --max-zoom 12 --bbox 120.9,23.4,121.1,23.6 \
  --workers 32 --max-rps 20 --output ./tiles --format mbtiles
```

补下载上次失败的：

```bash
python tile_download.py --url "..." --output ./tiles --retry-failed
```

## 测试

```bash
python -m unittest discover -s tests -p "test_*.py"   # 17 项，本地服务，不碰公共地图
python benchmarks/bench_resume.py                     # 续传前后对比
python tile_download.py --benchmark                   # 内置本地基准
```

## 注意

- **macOS** 两个架构分别下载，下错会提示架构不符
- **Linux** 包在较新的发行版上构建，老系统（如 CentOS 7）可能因 glibc 版本报错，这类情况用源码跑
- **Windows** 的 exe 由 PyInstaller 打包，个别杀软会误报，放行即可；不放心就用源码跑，反正零依赖
- 预览页从 CDN 加载 Leaflet，需要联网
- 请遵守目标服务的服务条款与版权要求，勿用于商业分发未授权数据

## 链接

- 仓库与完整文档：<https://github.com/giszhc/tile-download>
- 性能对比：[BENCHMARK.md](https://github.com/giszhc/tile-download/blob/main/BENCHMARK.md)
- 使用说明：[README](https://github.com/giszhc/tile-download#readme)
