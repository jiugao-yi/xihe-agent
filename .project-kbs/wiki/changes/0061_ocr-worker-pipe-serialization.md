---
name: 0061
description: 并行 dispatch 时 OCR worker pipe 竞争修复
metadata:
  type: change
  date: 2026-10-22
---

# OCR Worker Pipe 并行化竞争修复

## 问题

并行 image_ocr 调用（read-only 批处理合并）竞争同一个常驻 worker 的 `multiprocessing.Pipe`：
- 交织的 send/recv 帧导致协议不同步
- `UnpicklingError: invalid load key` / `_get_more_data: assert left > 0`
- 两个调用在 ~90s 后同时失败
- 模型误诊为"路径错误"

## 修复

在 `src/tools/ocr_tool.py` 中加线程锁，序列化 pipe 的 send/poll/recv 操作：

```python
import threading

_pipe_lock = threading.Lock()

def _call_worker(img_data):
    with _pipe_lock:
        _worker_conn.send(img_data)
        result = _worker_conn.recv()
    return result
```

worker 本身处理图片本来就是顺序的，所以吞吐量不变。

## 变更文件

- `src/tools/ocr_tool.py` — +22/-15 行

## 验证

无新增测试（单进程单 worker 的竞态无法在测试环境复现）；pytest 相关用例全绿。
