# 聆境瓦片下载器 · 使用说明

## 怎么运行

| 系统 | 怎么跑 |
|---|---|
| Windows | 双击 `聆境瓦片下载器.exe` |
| macOS / Linux | 终端里执行 `bash run.sh` |

不用装 Python。

## 按提示填 8 项

直接回车就用默认值。

| 提示 | 填什么 |
|---|---|
| 底图服务地址 | 要下的瓦片地址，含 `{z}/{x}/{y}` |
| 最大级别 | 填大点没关系，会自己降到服务真实上限 |
| 最小级别 | 回车 = 0 |
| 子域（可选） | 没有就回车 |
| 并发线程数 | 回车 = 16 |
| 输出目录 | 回车 = 当前目录 |
| 输出格式 | 回车 = mbtiles（推荐） |
| 裁剪范围 | `最小经度,最小纬度,最大经度,最大纬度`，**建议一定填** |

例子：裁剪范围填 `116.2,39.7,116.6,40.1`

## 下完怎么看

- **mbtiles 模式**：双击输出目录里的 `preview.cmd`（macOS / Linux 是 `preview.command`），
  浏览器打开 http://127.0.0.1:8000/index.html
- 也可以把 `.mbtiles` 直接拖进 QGIS
- **files 模式**：双击 `index.html`

## 中断了怎么办

`Ctrl+C` 随时停，已下载的都在。重跑同一条命令，会自动续传，已有的瓦片不再请求。

再按一次 `Ctrl+C` 是强制退出，明文提示排队中没写完的部分可能丢。

## 注意

- **范围一定要填**。不填是全球，18 级全球几百亿张，会被拦下来确认
- 目标服务没有数据的区域会返回空白图，属正常
- macOS 提示「无法验证开发者」：执行 `xattr -d com.apple.quarantine 聆境瓦片下载器`，或右键打开
- Windows 提示「未知发布者」或杀软误报：程序没买代码签名证书，放行即可
- 预览页需要联网加载地图组件（下载本身不需要）

## 进阶（可选）

命令行用法：`聆境瓦片下载器.exe --help`

批量下载多个地址：把任务写进一个 JSON，用 `--config tasks.json` 跑。
格式示例：

```json
{
  "defaults": {
    "bbox": "96.101,18.082,129.061,45.125",
    "max_zoom": 19,
    "workers": 16
  },
  "tasks": [
    {"name": "任务A", "url": "https://example.com/a?img=a-{z}-{x}-{y}", "output": "F:/tiles/a"},
    {"name": "任务B", "url": "https://example.com/a?img=b-{z}-{x}-{y}", "output": "F:/tiles/b"}
  ]
}
```

源码与完整文档：https://github.com/giszhc/tile-download
官网：https://giszhc.github.io/tile-download/
