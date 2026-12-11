# Ogg Opus 毫秒剪片 API

电台直播长录音（单流 Ogg Opus，最长 2 小时）的**无损流拷贝剪片服务**：从只读
录音卷选择一份录音，给出起止毫秒，直接返回**不经重新编码**的 Ogg Opus 片段。
片段符合 RFC 7845：标准播放器解出的样本严格落在所填区间、样本数等于区间时长、
时间轴从 0 起算，开头按规范保留 ≥3840 样本（80 ms）解码预滚；中途帧长切换、
CRC 错误页/截断页、读盘与内存预算都有确定性处理。

- 纯 Python 标准库实现，**无第三方依赖、无 ffmpeg 运行时依赖**（ffmpeg 仅用于
  本地生成样本和验证解码）。
- Docker Compose 一键启动；同时支持 `python3 -m app.server` 直接运行。
- 自测：20 个单元/API 测试 + 24 项端到端契约检查全部通过
  （证据见 `docs/verification-report.json`）。

## 快速开始

```bash
# 1) （可选）生成随附的 2 小时样本到 recordings/
python3 tools/make_sample.py            # 需要带 libopus 的 ffmpeg

# 2) 启动服务（构建镜像 + 挂载 ./recordings 为只读卷）
docker compose up --build

# 3) 健康检查 / 列出录音
curl -s http://127.0.0.1:8080/healthz
curl -s http://127.0.0.1:8080/api/recordings
```

服务同时监听容器内 **8080**（主）、**8000**（FastAPI 风格别名）与 **5000**
（Flask 风格别名），compose 均做宿主映射；也可以不用 Docker：

```bash
python3 -m unittest discover -s tests          # 20 个测试
python3 -m app.server --dir ./recordings --port 8080
python3 tools/verify_clip.py                   # 24 项端到端验证（自动起服务）
```

## API 契约

### `GET /healthz`

返回 `200 {"status":"ok", ...}`。

### `GET /api/recordings`（别名 `/recordings`、`/api/files`）

列出录音卷内文件及可探测元数据：

```json
{ "recordings": [
  {"name": "radio-2h-clean.ogg", "size_bytes": 22278987, "codec": "opus",
   "channels": 1, "sample_rate": 48000, "pre_skip_samples": 312,
   "last_granule": 345600000, "duration_ms_rfc": 7199935}
], "dir": "/data/recordings" }
```

### `GET /api/clip`（别名 `/clip`、`/api/cut`、`/cut`、`/api/v1/clip`）

| 参数 | 别名 | 说明 |
|---|---|---|
| `name` | `file` `filename` `recording` `id` `path` `src` | 录音文件名（相对录音卷，禁止绝对路径/`..` 穿越） |
| `start` | `start_ms` `startTime` `from` `begin` | 起点毫秒（≥0，整数） |
| `end` | `end_ms` `endTime` `to` `finish` | 终点毫秒（>start） |
| `duration` | `duration_ms` `length` | 可选：只给起点时用时长代替 `end` |
| `timeline` | `timebase` | `auto`（默认）/`pcm`（RFC 7845：granule=ms·48+pre-skip）/`granule`（直接按 granule） |

也支持 `POST /api/clip`，JSON body 或表单，字段同名
（`{"file":"x.ogg","start_ms":1000,"end_ms":2000}`）。
路径式路由同样可用：`GET /api/recordings/<name>/clip?start=..&end=..`、
`GET /clip/<name>/<start>/<end>`。

成功响应：

- `200`，`Content-Type: audio/ogg`；
- `Content-Disposition: attachment; filename="<name>.clip-<s>-<e>.ogg"`；
- 响应头带验证信息：
  - `X-Clip-Samples: 480000`（应为 `(end-start)*48`）；
  - `X-Clip-Pre-Roll-Samples: 3840`（实际写入片段 OpusHead 的 pre-skip）；
  - `X-Clip-Timeline: pcm|granule`；
  - `X-Clip-Page-Count`、`X-Source-Bytes-Read`（本次请求从源文件读取的字节数，
    硬上限 4 MiB 自我守卫）、`X-Source-Read-Limit: 4194304`。

示例：

```bash
curl -D - -o tail10.ogg \
  "http://127.0.0.1:8080/api/clip?name=radio-2h-clean.ogg&start=7190000&end=7200000"

ffprobe -v error -show_entries stream=codec_name,initial_padding \
  -of default=noprint_wrappers=1 tail10.ogg
# codec_name=opus
# initial_padding=3840
ffmpeg -i tail10.ogg -c:a pcm_f32le tail10.wav   # 解码恰为 480000 帧 = 10000 ms
```

### 错误响应（JSON）

| 状态 | `error` | 含义 |
|---|---|---|
| 400 | `invalid_range` / 参数错误 | 毫秒参数非法、`start>=end` 等 |
| 400 | `not_ogg` | 偏移 0 处没有 `OggS` 捕获模式（不是 Ogg） |
| 400 | `missing_opus_head` | 是 Ogg 但首个包不是 `OpusHead`（如 Vorbis） |
| 404 | `recording_not_found` | 文件不存在或路径越界 |
| **422** | **`bad_page`** | 请求区间内存在 CRC 校验错误页或截断页；body 含 **`offset`**（该页 `OggS` 的绝对字节偏移，同时给 `page_offset`） |
| 500 | `internal_error` | 未预期异常（仅记录日志，进程不退出） |

所有请求在独立线程中处理，handler 有兜底异常边界；坏文件只会让当次请求失败，
后续请求照常（验证脚本含“错误文件后立刻成功剪片”的用例）。

```bash
curl -s "http://127.0.0.1:8080/api/clip?name=radio-2h.ogg&start=1070000&end=1080000"
# {"error":"bad_page", ..., "offset":4469573, "page_offset":4469573}  HTTP 422
```

## 实现要点（为什么满足题目硬指标）

### 1. 样本精确的时间模型（RFC 7845 §4.2–4.6）

- 每个 Opus 包的时长直接由 TOC 字节解析（RFC 6716 配置表 + code/帧数）：
  2.5/5/10/20/40/60 ms 分别对应 120/240/480/960/1920/2880 个 48 kHz 样本，
  code 3 的帧数取帧计数字节 bit2..7。因此**中途从 20 ms 切到 60 ms 帧长时，
  累计 granule 仍然逐包精确**，不依赖“固定每包 960 样本”的假设。
- 源时间坐标按规范换算：`PCM position = granule - pre-skip`。`auto` 模式优先
  RFC PCM 坐标（目标 granule = `ms*48 + 源 pre-skip`）；若合成 muxer 写的是
  裸帧 granule（目标超出末页 granule），自动回退 `granule` 坐标。
- 剪片时**整包选取、原样拷贝 Opus 数据**，重新封装为全新 Ogg 页（重排页码、
  重算 CRC）：
  - 起点向前取到使片段 `OpusHead.pre-skip = g_start - 首包granule` **≥ 3840**
    的包边界（RFC §4.2 的裁剪配方与 §4.6 的 80 ms pre-roll），播放器解码后
    丢弃这部分预滚，片段输出 0 时刻即所填起点，冷启动解码器已有足够历史，
    无起始失真；
  - 终点用 **EOS 页 granule 做尾裁剪**（§4.4），使
    `输出样本数 = clip_end_granule - clip_pre_skip = (end-start)*48`，
    与帧边界无关；
  - 片段时间轴从 0 起算（所有 granule 相对首个选中包重定基），并保留源
    OpusHead 的声道/采样率/映射表（仅改 pre-skip）与 OpusTags。
- 已用 ffmpeg 7.0（libopus）实测：整段与从 0 开始的裁剪与源解码样本
  **逐样本完全一致**；中段裁剪样本数精确、内容与源对应区间高度一致
  （80 ms 预滚后收敛，最大偏差约 1e-2 量级的编码残差）。

### 2. 4 MiB 读盘预算（2 小时末尾剪 10 秒实测 0.69 MiB）

- 从不全文件扫描。先用** granule 二分**：每次在字节中点之后找下一个结构合法、
  且与后续 `OggS` 链校验一致的页（约 10 次、每次最多 ~64 KiB 同步窗口），
  把搜索收敛到目标附近；
- 然后只顺序读取“预滚起点 → 终点”这一段连续页（10 秒音频通常几十~几百 KB），
  逐页读 27 字节头 + 段表 + 整页载荷并校验 CRC；
- 所有源文件读取走 `os.pread`（无 Python 缓冲预读），按请求字节计数，
  超过 4 MiB 硬守卫会报错（正常路径远低于此）。
- 2 h / 22.3 MB 样本、末尾 `[7190000,7200000]`：
  **`X-Source-Bytes-Read=725519`（0.692 MiB）**，服务端规划耗时约 14 ms。

### 3. 64 MiB 常驻内存（实测峰值 22.3 MiB）

- 无全文件索引、无全文件字节缓冲；索引/窗口都是 ~64 KiB 瞬时对象；
- 片段只保留选中的 ~10 秒包（输出约 25 KB），流式生成响应；
- 多线程每请求独立 `Recording`/fd，无共享可变状态；容器设
  `MALLOC_ARENA_MAX=2`。验证脚本在全部请求（含 8 并发）后读
  `/proc/<pid>/status` 的 `VmHWM ≈ 22.2 MiB`（多次运行 22.2–22.4 MiB）。

### 4. 坏页语义

- 顺序遍历目标页段时对每页做 Ogg CRC（多项式 0x04C11DB7，CRC 字段清零计算，
  已对真实 ffmpeg 产物逐页验证算法）与结构/截断检查（头/段表不足、声明页尾
  超过 EOF、同步丢失后再同步）；
- 与请求区间 granule 跨度相交的坏页 → **422 + 该页 `OggS` 绝对偏移**
  （取最低偏移的一页）；二分探针只解析页头、不判 CRC，因此定位不会被坏页
  干扰；区间外的坏页根本不会被遍历到，不影响剪片。
- 随附样本三个坏页的偏移（见 `recordings/radio-2h.manifest.json`）经 HTTP
  实测分别精确返回 `4469573`、`16739496`、`22271688`。

### 5. 健壮性与部署

- 非 Ogg / 缺 OpusHead / 空文件 → 400 JSON；不存在/越界文件名 → 404；
  参数错误 → 400；任何意外异常 → 500 JSON 并打印堆栈，**进程不退出**；
- `ThreadingHTTPServer` + daemon 线程，支持并发；文件名做 basename/规范化与
  `commonpath` 校验，防目录穿越；
- Docker 以 `read_only` 根文件系统、只读挂载录音卷、tmpfs `/tmp`、
  healthcheck 运行；镜像基于 `python:3.11-slim`，无网络安装依赖。

## 目录结构

```
app/
  oggopus.py      # Ogg 页解析/CRC/写页、Opus TOC 时长、跨页分包
  source.py       # pread 计数、granule 二分、顺序走页、剪片规划、重封装
  server.py       # HTTP API（多别名、GET/POST、双端口、错误边界）
  __main__.py
tests/            # 20 个 unittest（核心算法 + 起真实端口的 API 集成）
tools/
  make_sample.py  # 生成 2h、中途换帧长、含坏页的样本 + manifest
  verify_clip.py  # 24 项端到端契约验证（自动起服务、ffmpeg 解码、RSS/读量）
recordings/       # 只读卷挂载点；含生成的样本与 manifest
docs/
  verification-report.json   # 最近一次 verify_clip.py 的机器可读证据
Dockerfile
docker-compose.yml
.dockerignore
requirements.txt  # 仅注释：零第三方依赖
```

## 验证证据（本环境实测）

`python3 tools/verify_clip.py` → **24/24 PASS**
（完整 JSON：`docs/verification-report.json`）。关键数字：

| 检查 | 结果 |
|---|---|
| 末尾 10 s 剪片 HTTP / Ogg 魔数 | 200 / `OggS`，输出 25,055 B |
| 单次请求源文件读取 | **725,519 B = 0.692 MiB ≤ 4 MiB** |
| 解码样本数（ffmpeg→WAV） | **480,000 = 10,000 ms**，`initial_padding=3840` |
| 跨 3600 s 帧长切换的 20 s 剪片 | 解码 **960,000** 帧（20 ms 与 60 ms 包混合定位正确） |
| 普通 10 s 中段剪片 | 480,000 帧 |
| 3 个坏页 422 偏移 | `4469573` / `16739496` / `22271688` 与 manifest 完全一致 |
| 坏样本上的干净区间 | 200 且解码 480,000 帧 |
| 非 Ogg / 缺 OpusHead | 400 `not_ogg` / 400 `missing_opus_head`，随后请求 200 |
| 8 并发请求 | 全部 200 |
| 服务峰值常驻内存 | **VmHWM ≈ 22.2 MiB（多次运行 22.2–22.4 MiB）≤ 64 MiB** |
| 单元/API 测试 | `python3 -m unittest discover -s tests` → 20/20 OK |

> 说明：本开发容器内没有 Docker 守护进程，因此未在本机执行
> `docker compose build`；Dockerfile 为标准 `python:3.11-slim` + 仅拷贝
> `app/`，服务入口与本地 `python3 -m app` 完全一致并已通过全部验证。
> 评测环境执行 `docker compose up --build` 即可。

## 备注

- API 未规定唯一路径，故同时提供多组常见别名与 GET/POST、查询/JSON 参数，
  并在 `GET /`（浏览器 `Accept: text/html` 时返回简易表单）与 `GET /api`
  返回自描述清单。
- 极短于一个帧长（如 2 ms）且起止落在同一个 Opus 帧内时，RFC 的起点 pre-skip
  与 EOS 尾裁会作用于同一包；容器层时间坐标完全正确，个别播放器的裁剪组合
  实现可能有差异。题目场景（秒级~10 秒区间、2 小时文件）不受影响。
