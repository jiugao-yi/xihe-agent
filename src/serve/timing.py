"""Timing trace endpoints — span-tree history for the desktop timing tab.

Reads turn_traces/turn_spans (written by agent._finalize_trace) — orthogonal
to the execution-flow trace endpoint (GET /convs/{conv_id}/trace/{msg_id}).
Aggregation is a plain SQL SUM over the flat turn_traces rows.
"""

import asyncio
from core.session import session_store, trace_store
import logging

from aiohttp import web

logger = logging.getLogger("serve.timing")


def add_routes(router, app):
    async def timing_turn(request):
        conv_id = request.match_info["conv_id"]
        turn_id = (request.match_info.get("turn_id") or "").strip()
        if not turn_id:
            return web.json_response({"conv_id": conv_id, "timing": None})

        def work():
            # Path param IS the full session_key (clients address
            # conversations by key)
            session_key = str(conv_id)
            rec = trace_store.get_turn_trace(turn_id)
            # turn_id is globally unique, but scope the read to the conv so a
            # guessed id can't pull another conversation's trace
            if rec is None or rec.get("session_key") != session_key:
                return {"conv_id": conv_id, "timing": None}
            return {"conv_id": conv_id, "timing": rec}

        loop = asyncio.get_running_loop()
        return web.json_response(await loop.run_in_executor(None, work))

    async def timing_summary(request):
        conv_id = request.match_info["conv_id"]

        def work():
            # Path param IS the full session_key (clients address
            # conversations by key)
            session_key = str(conv_id)
            return {"conv_id": conv_id,
                    "summary": trace_store.aggregate_turn_traces(session_key)}

        loop = asyncio.get_running_loop()
        return web.json_response(await loop.run_in_executor(None, work))

    router.add_get("/convs/{conv_id}/timing/{turn_id}", timing_turn)
    router.add_get("/convs/{conv_id}/timing-summary", timing_summary)
