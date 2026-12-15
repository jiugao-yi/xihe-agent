"""Shared plumbing across the serve business modules: platform identity, WS
wire limits, and the plain-function helpers the stateless modules use."""

import asyncio
import json as _json
from functools import wraps

from aiohttp import web

# --- UTF-8 JSON: preserve non-ASCII in serve responses --------------------
# aiohttp's json_response / WebSocketResponse.send_json default to
# json.dumps(ensure_ascii=True), which escapes Chinese as \u4e2d\u6587.
# Both accept a `dumps` kwarg, so we inject ensure_ascii=False here —
# one patch fixes all 99 REST json_response calls + 12 ws.send_json calls
# across the serve layer without touching each call site.
_orig_json_response = web.json_response


@wraps(_orig_json_response)
def _utf8_json_response(*args, dumps=None, **kwargs):
    if dumps is None:
        dumps = lambda obj, **kw: _json.dumps(obj, ensure_ascii=False, **kw)
    return _orig_json_response(*args, dumps=dumps, **kwargs)


web.json_response = _utf8_json_response

_orig_send_json = web.WebSocketResponse.send_json


@wraps(_orig_send_json)
async def _utf8_send_json(self, *args, dumps=None, **kwargs):
    if dumps is None:
        dumps = lambda obj, **kw: _json.dumps(obj, ensure_ascii=False, **kw)
    return await _orig_send_json(self, *args, dumps=dumps, **kwargs)


web.WebSocketResponse.send_json = _utf8_send_json

# Platform id for serve sessions; grep-visible in sessions.db/logs. Coupled to
# the desktop's session filters — rename in both places.
_PLATFORM = "serve"
_DEFAULT_USER = "desktop"

# Cap on a tool_result payload sent over the WS. Aligned with the
# tool_result_storage spill threshold: at or below it the full content IS in
# sessions.db, so nothing is lost by sending it whole; above it the history
# only ever held the preview + side-store path, which /toolresult serves.
#
# 截断契约（三模式规则的推论）：内核不做显示性裁剪——显示效果归端点（桥的
# 4000 字降级 / CLI 字符替换 / 桌面折叠懒加载）。内核只保留两类与显示无关
# 的截断：模型上下文预算（tool_result_storage spill）与这里的传输硬顶；
# 超限内容的全文一律走引用（/toolresult、/toolargs、trace）由端点按需取。
# `truncated` 标志只表达本硬顶（≠ 模型预算 stub——进 emitter 的 result
# 已是预算层决定的最终形态）。
_WS_RESULT_LIMIT = 15_000

# Cap on a persisted-reasoning payload sent over the WS (historical 思考 card).
# Reasoning can run long; the desktop collapses it past a preview, and the full
# text stays in sessions.db. Generous so normal thinking survives intact.
_WS_REASONING_LIMIT = 8000

# Cap on tool-call args carried by the live WS event. The agent passes FULL
# args; the emitter slices here and rings the full copy for GET /toolargs
# (live on-demand fetch — history turns get full args via the trace endpoint).
_WS_ARGS_LIMIT = 500

# Cap on turn_start's triggering-message preview. Full text is authoritative
# from the transcript (GET /convs/{key}/messages).
_WS_TURN_TEXT_LIMIT = 1000

# ---- 传输硬顶一览（截断契约，见 CLAUDE.md 三模式条目）------------------------
# turn_start 预览  _WS_TURN_TEXT_LIMIT  1000    全文 → /convs/{key}/messages
# tool_result     _WS_RESULT_LIMIT     15000    全文 → /toolresult（超限走 spill）
# tool_call args  _WS_ARGS_LIMIT        500    全文 → /toolargs / trace
# reasoning       _WS_REASONING_LIMIT  8000    全文 → sessions.db / trace
# 显示裁剪归端点（桥 4000 字降级 turn_feed._MAX_MESSAGE / CLI 字符替换 /
# 桌面折叠懒加载）——内核侧只保留以上传输硬顶，超限必带引用。


def err(status: int, msg: str) -> web.Response:
    return web.json_response({"ok": False, "error": msg}, status=status)


def run(work):
    return asyncio.get_running_loop().run_in_executor(None, work)


class HttpError(Exception):
    """Raised by executor work; the handler maps it to its status/message."""

    def __init__(self, status: int, msg: str):
        super().__init__(msg)
        self.status, self.msg = status, msg
