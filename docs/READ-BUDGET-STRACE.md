# 读盘预算的独立 syscall 级验证

`tools/verify_clip.py` 通过响应头 `X-Source-Bytes-Read`（服务内
`os.pread` 请求字节计数）报告尾剪读盘量。为独立交叉验证，用
`strace 6.1` 包裹真实服务进程，对一次 HTTP 尾剪请求
（`GET /api/clip?name=radio-2h-clean.ogg&start=7190000&end=7200000`，
2 小时 / 22,278,987 字节样本）跟踪 `pread64`/`openat`：

- 样本文件在该请求中打开为 fd 5；
- 该 fd 上共 **45 次 `pread64`**，请求字节与返回字节均为
  **725,519 B = 0.692 MiB**；
- 与响应头 `X-Source-Bytes-Read: 725519` 完全一致；
- 远低于题目要求的单次请求 4 MiB（余量约 5.8 倍）。

内存侧证据见 `verification-report.json` 中
`server_rss_peak_under_64mib`（全部检查 + 8 并发后 VmHWM ≈ 22.4 MiB）。

## 复现命令（strace 仅为验证工具，不是服务依赖）

```bash
strace -qq -f -e trace=pread64,openat -o trace-server-tail.log \
  python3 -u -m app.server --dir recordings --port 18090 \
    --no-alt-port --no-extra-port
# 另一个终端发起请求：
curl -D - -o tail10.ogg \
  "http://127.0.0.1:18090/api/clip?name=radio-2h-clean.ogg&start=7190000&end=7200000"
# 解析日志：按 openat 中 radio-2h-clean.ogg 的返回 fd，
# 汇总该 fd 全部 pread64 的第 3 个参数（count）与返回值。
```

## 24 项端到端检查

最新一次 `python3 tools/verify_clip.py` 结果为 **24/24 PASS**，机器可读
明细见同目录 `verification-report.json`。
