交互式下载 XYZ 瓦片底图，纯标准库、零依赖。下载前先探明服务实际支持到第几级，产物默认存成 MBTiles 单文件，下载完自带离线预览。

## 下载

| 系统 | 文件 | 怎么用 |
|---|---|---|
| Windows x64 | `tile-download-windows-x64.zip` | 解压后双击 `tile-download.exe` |
| Linux x64 | `tile-download-linux-x64.tar.gz` | 解压后执行 `bash run.sh` |
| macOS Apple Silicon | `tile-download-macos-arm64.tar.gz` | 解压后执行 `bash run.sh` |
| macOS Intel | `tile-download-macos-x64.tar.gz` | 解压后执行 `bash run.sh` |

压缩包里同时有独立可执行文件、`tile_download.py` 源码和启动脚本。启动脚本会优先执行同目录的二进制，找不到才回退到 `python3` / `py` / `python`（这种情况需要 Python ≥ 3.10）。**不用装 Python。**

macOS 两个架构别下错：M 系列芯片用 `arm64`，Intel Mac 用 `x64`。首次打开若提示「无法验证开发者」，`run.sh` 会尝试去掉隔离标记，不行就手动 `xattr -d com.apple.quarantine tile-download`。

## 本版新增

**自动对齐级别。** 填的「最大级别」比服务实际支持的大，以前会硬爬到底——很多底图服务对超范围级别不报错，照样回 `200` + 一张空白占位图，几级下来就是几十万次白跑。

现在下载前先探测：同一级取多张互不相同的瓦片比内容（不是状态码），内容全同且与更高一级相同即判为占位图跳过；内容全同但与更高一级不同则视为合法的区域空白瓦片，级别照常可用。判不出来就保持原值，不误砍。

实测某服务填 19 级，自动降到 12 级，任务数从 124,750 张降到 32 张。探测只发几十个请求，可 `PROBE_ENABLED = False` 关掉。

**默认输出 MBTiles。** 目录树写小文件在 NTFS 上实测只有 325 张/秒，几十万张就是硬瓶颈；写进 SQLite 单文件实测 60,301 张/秒。QGIS / GDAL 直接能开，也不会再出现几十万个小文件挪不动、备份慢、杀软扫到卡死。

运行第 7 个提示选 `mbtiles`（默认）/ `files` / `both`。

**预览不用 Python 了。** MBTiles 是单文件库，浏览器没法直接读，所以下载完会生成双击启动脚本：Windows 是 `preview.cmd`，macOS / Linux 是 `preview.command`，点一下就会起本地服务并给出预览地址。

**macOS Intel 包。** 上一版只有 arm64 构建。

**其他**：散图模式支持断点续传（已有瓦片跳过）；`200` 但内容是 HTML / JSON 的错误页不再写盘；任务改成流式生成，全球高倍级不会再被任务列表吃光内存；进度每秒刷新并给出剩余时间。

**体积**：打包排掉了用不到的标准库（`tkinter` / `unittest` / `setuptools` / `multiprocessing` / `asyncio` 等），Linux 与 macOS 额外 `--strip` 去符号表。Linux 包从 23.4 MB 降到 9.7 MB。

**修复双击闪退**：以前双击 exe 跑完，进程一退窗口就关掉，看起来像崩溃。现在结束时停一次回车；真出异常会把 `crash.log` 写到 exe 同目录，窗口关掉也能查。管道 / 重定向调用不会多停这一步。

**修复「不填范围 → 探测把级别砍到 0」**：留空裁剪范围等于全球，全球采样点大半落在服务覆盖区外，每级只能取到同一张空白图，会被误判成级别不支持。现在不填范围时直接跳过探测并提示；采样点不足时保持原级别而不是砍到当前级；探测结果低于最小级别时判为不可信、保持原设置。

**MBTiles 支持断点续传**：启动时把库里已有瓦片读进内存，`Ctrl+C` 中断后重跑不会重下已经拿到的。

> 觉得慢先看这里：吞吐 = 并发 ÷ 单请求耗时。某服务单请求 0.6 秒、16 并发就是 25 张/秒，这是对端速度，换语言、换框架都不会变快。把「并发线程数」填到 96 大约 150 张/秒，填到 192 大约 300 张/秒；失败数开始涨说明被限流，退回去一档。

## 主要特性

- **快**：每线程一条 keep-alive 长连接，并发可调。本地实测 295 张/秒（4 线程 + 每请求 sleep 的写法只有 6.6 张/秒）
- **防反爬**：随机 User-Agent / Referer、请求抖动打散脉冲、子域按线程分散、错误分类退避——429 长退避、5xx 短退避
- **通用**：任何标准 `{z}/{x}/{y}` 切片服务都能用，支持 `{s}` 子域，例如高德影像
  `https://webst0{s}.is.autonavi.com/appmaptile?style=6&x={x}&y={y}&z={z}`
- **支持代理**：自动读 `HTTP_PROXY` / `HTTPS_PROXY`，https 走 CONNECT 隧道；本地 / 内网地址自动直连
- **随时中断**：`Ctrl+C` 立刻停止发起新请求，已下载的瓦片全部保留，预览照常生成
- **自带预览页**：Leaflet 单页，起点对准裁剪范围中心，右上角实时显示当前级别，自动识别瓦片像素尺寸（256 / 512 / 128）
- **防误操作**：预估超过 100 万张时二次确认

## 快速开始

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

最大级别可以放心往大了填，超出服务能力会自己降下来并告诉你降到了几级。

裁剪范围建议一定填。不填就是全球，18 级全球瓦片是数百亿量级。

下载完成后看结果：

```bash
cd 输出目录
# mbtiles 模式：双击 preview.cmd / preview.command
# files 模式：双击 index.html
```

或者直接用 QGIS 把 `.mbtiles` 拖进去。

## 注意

- **macOS** 两个架构分别下载，下错会提示架构不符
- **Linux** 包在较新的发行版上构建，老系统（如 CentOS 7）可能因 glibc 版本报错，这类情况用源码跑
- **Windows** 的 exe 由 PyInstaller 打包，个别杀软会误报，放行即可；不放心就用源码跑，反正零依赖
- 预览页从 CDN 加载 Leaflet，需要联网
- 请遵守目标服务的服务条款与版权要求，勿用于商业分发未授权数据

## 链接

- 仓库与完整文档：<https://github.com/giszhc/tile-download>
- 使用说明与实现细节：[README](https://github.com/giszhc/tile-download#readme)
