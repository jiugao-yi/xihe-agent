"""The knowledge business: the desktop's 记忆 page (long-term memory read/
write) and 知识库 page (read-only KBS browsing) — stateless module functions,
no ServeApp state.

Memory is the same store the agent tools use: same injection scan; storage
is the memories table in sessions.db, reached via the memory_store module."""

import json
from core.session import memory_store
from core.services import memory   # injection scan
import logging

from aiohttp import web

from gateway.serve._common import HttpError, err, run

logger = logging.getLogger(__name__)


async def get_memory(request):
    
    def work():
        data = memory_store.get_memories()
        items = sorted(
            ({"key": k, "value": v if isinstance(v, str) else str(v)}
             for k, v in data.items()),
            key=lambda e: e["key"])
        return {"items": items, "count": len(items)}

    return web.json_response(await run(work))


async def put_memory(request):
    """Upsert one entry; ``previous_key`` performs a rename in the same write."""
    
    try:
        body = await request.json()
    except Exception:
        return err(400, "invalid json")
    if not isinstance(body, dict):
        return err(400, "body must be a mapping")
    key, value = body.get("key"), body.get("value")
    previous_key = body.get("previous_key")
    if (not isinstance(key, str) or not key or key != key.strip()
            or len(key) > 200):
        return err(400, "key must be a non-empty trimmed string (<= 200 chars)")
    if not isinstance(value, str):
        return err(400, "value must be a string")
    if len(value) > 100_000:
        return err(400, "value too large (max 100000 chars)")
    if previous_key is not None and not isinstance(previous_key, str):
        return err(400, "previous_key must be a string")

    # keys are injected into the system prompt verbatim next to values —
    # the tool surface never scanned them, this one does
    for label, content in (("key", key), ("value", value)):
        scan_err = memory.scan_memory_content(content)
        if scan_err:
            return err(400, f"{label}: {scan_err}")

    renaming = bool(previous_key) and previous_key != key

    def work():
        # 键级操作(非整表替换)——与 agent 侧的行级写入共享竞态安全
        if renaming:
            existing = memory_store.get_memories()
            if previous_key not in existing:
                raise HttpError(409, "原键不存在(数据已被修改),请刷新后重试")
            # 单事务重命名:delete+upsert 分两个事务会在中间崩溃时丢值
            memory_store.rename_memory(previous_key, key, value)
        else:
            memory_store.upsert_memory(key, value)
        out = {"ok": True, "key": key}
        if renaming:
            out["renamed_from"] = previous_key
        return out

    try:
        return web.json_response(await run(work))
    except HttpError as e:
        return err(e.status, e.msg)
    except Exception as e:
        logger.exception("memory write failed")
        return err(500, f"write failed: {e}")


async def delete_memory(request):
    
    key = request.query.get("key", "")
    if not key:
        return err(400, "key is required")

    def work():
        deleted = memory_store.delete_memory(key)
        return {"ok": True, "deleted": deleted, "key": key}

    try:
        return web.json_response(await run(work))
    except HttpError as e:
        return err(e.status, e.msg)
    except Exception as e:
        logger.exception("memory delete failed")
        return err(500, f"delete failed: {e}")


async def get_kbs(request):
    from tools import kbs_tool

    def work():
        root = kbs_tool._resolve_root()
        exists = root.exists()
        try:
            digest = json.loads(kbs_tool._kbs_status({}))
        except Exception:
            digest = {}
        return {
            "enabled": kbs_tool._check_kbs(),
            "initialized": exists,
            "root": str(root),
            "status": digest,
            "domains": kbs_tool._list_domains(root) if exists else [],
            "pages": kbs_tool._list_kbs_pages(root) if exists else [],
            "wiki": kbs_tool._list_wiki_files(root) if exists else [],
            "candidates": kbs_tool._list_kbs_candidates(root) if exists else [],
        }

    return web.json_response(await run(work))


async def get_kbs_page(request):
    from tools import kbs_tool

    rel = request.query.get("path", "")

    def work():
        # the path arrives from a client — escapes are rejected, not read
        root = kbs_tool._resolve_root().resolve()
        p = (root / rel).resolve()
        if root not in p.parents or p.suffix.lower() != ".md":
            return {"ok": False, "error": "path-rejected"}
        if not p.is_file():
            return {"ok": False, "error": "not-found"}
        text = p.read_text(encoding="utf-8", errors="replace")
        return {"ok": True, "rel": rel, "title": p.stem,
                "content": text, "bytes": len(text)}

    try:
        return web.json_response(await run(work))
    except OSError as e:
        return web.json_response({"ok": False, "error": f"read failed: {e}"})


def add_routes(router):
    router.add_get("/memory", get_memory)
    router.add_put("/memory", put_memory)
    router.add_delete("/memory", delete_memory)
    router.add_get("/kbs", get_kbs)
    router.add_get("/kbs/page", get_kbs_page)
