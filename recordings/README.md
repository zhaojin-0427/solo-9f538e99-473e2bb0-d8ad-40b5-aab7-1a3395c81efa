# recordings/ — 只读录音卷（Docker Compose 挂载到 `/data/recordings:ro`）

把要剪的 Ogg Opus 录音放到本目录即可，例如：

```
recordings/
  radio-2h.ogg                  # 随任务规格生成的 2 小时样本（中途换帧长 + 坏页）
  radio-2h.manifest.json        # 坏页精确偏移/时间清单（验证用）
  radio-2h-clean.ogg            # 同一内容的无坏页副本（读预算/样本数验证用）
  radio-2h-clean.manifest.json
```

`radio-2h*.ogg` 由 `../tools/make_sample.py` 生成（真实 Opus 包模板循环重混，
20 ms → 60 ms 帧长切换，注入 2 个 CRC 坏页和 1 个截断页）。重新生成：

```bash
# 需要带 libopus 的 ffmpeg（可用 FFMPEG=/path/to/ffmpeg 指定）
python3 tools/make_sample.py
```

评测方自带的样本只需放入本目录（或用自己的 compose 覆盖挂载），服务不依赖
这些生成文件；`/api/recordings` 会列出目录内全部普通文件，剪片时再做
Ogg/Opus 识别校验。
