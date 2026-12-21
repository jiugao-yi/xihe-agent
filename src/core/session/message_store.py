"""messages + message_meta + compactions - the conversation ledger."""
import json
import logging
import uuid
from typing import Optional

from core.session._base import get_db
from core.session._types import INTERNAL_USER_PREFIX, _now, _strip_approval, _strip_delivery

logger = logging.getLogger(__name__)


def append_message(session_id: str, role: str,
                   content: Optional[str] = None,
                   tool_calls: Optional[str] = None,
                   tool_call_id: Optional[str] = None) -> None:
    from core.session import session_store
    if role == "system":  # rebuilt per turn, never persisted (rewrite_messages)
        return
    now = _now()
    db = get_db()
    # One transaction for ord-compute + INSERT: two concurrent appends would
    # otherwise read the same max(ord) and stamp duplicate row orders.
    with db.transaction():
        db.execute(
            "INSERT INTO messages (id, session_id, role, content, tool_calls, tool_call_id, ord, created_at, session_key) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (uuid.uuid4().hex, session_id, role, content, tool_calls, tool_call_id,
             _next_ord(session_id), now, session_store.session_key_of(session_id)),
        )
    db.execute(
        "UPDATE sessions SET updated_at = ? WHERE session_id = ?",
        (now, session_id),
    )
    db.commit()


def _next_ord(session_id: str) -> int:
    """The next in-conversation row order value (max + 1; 0 when empty).
    Keyed by conversation, not round — reset switches session_id but the
    transcript order must keep increasing."""
    from core.session import session_store
    key = session_store.session_key_of(session_id)
    if key is None:
        return 0
    row = get_db().execute(
        "SELECT max(ord) AS max_ord FROM messages WHERE session_key = ?",
        (key,),
    ).fetchone()
    return 0 if row is None or row["max_ord"] is None else row["max_ord"] + 1


def truncate_messages_from(session_key: str, session_id: str,
                           from_id: str) -> int:
    """Delete the message row ``from_id`` (uuid) and everything after it —
    conversation-wide ord order, across all reset rounds (the target user
    row may sit in an earlier round than the current one). Meta rows go
    with them (foreign_keys is off, CASCADE inert). Returns the number of
    deleted rows; 0 (with a warning logged) when the target id doesn't
    exist."""
    db = get_db()
    dead = db.execute(
        "SELECT id, session_id, turn_id FROM messages WHERE id IN ("
        "SELECT id FROM messages WHERE session_key = ? OR session_id = ?) "
        "AND ord >= (SELECT ord FROM messages WHERE id = ?)",
        (session_key, session_id, from_id),
    ).fetchall()
    if not dead:
        # ord >= NULL → NULL → 静默删 0 行；打日志防"成功但没删"的
        # 客户端（旧 int id / 已删 id / 跨会话 id）排查盲区
        logger.warning("truncate_messages_from: target id %r not found "
                       "(session_key=%s) — deleted nothing", from_id, session_key)
        return 0
    dead_ids = [d["id"] for d in dead]
    affected_session_ids = {d["session_id"] for d in dead}
    # Multi-statement destructive write: one transaction, or a mid-body
    # failure leaves partial DELETEs uncommitted on the shared connection
    # (the next unrelated commit() would land them).
    with db.transaction():
        ph = ",".join("?" * len(dead_ids))
        cur = db.execute(
            f"DELETE FROM messages WHERE id IN ({ph})", dead_ids)
        delete_meta(dead_ids)
        # Compactions anchored inside the deleted span are invalid (their view
        # would slice at missing rows) — drop them; load_context_messages on a
        # full view just returns the truncated history. Only check compactions
        # for the session_ids whose messages were actually deleted.
        dead_set = set(dead_ids)
        for comp in compactions_for_session_key(session_key):
            if (comp["session_id"] in affected_session_ids
                    and (comp["head_end_id"] in dead_set
                         or comp["tail_start_id"] in dead_set)):
                delete_compaction(comp["id"])
        # Timing traces of the deleted turns go with them (a regenerated turn
        # re-records under a NEW turn_id — stale rows here would point at
        # deleted messages). Any turn touched by the cut is swept whole.
        dead_turns = {d["turn_id"] for d in dead if d["turn_id"]}
        if dead_turns:
            pht = ",".join("?" * len(dead_turns))
            db.execute(
                f"DELETE FROM turn_traces WHERE turn_id IN ({pht})",
                list(dead_turns))
    return cur.rowcount


def user_row_id_for_turn(session_key: str, turn_id: str) -> "str | None":
    """The turn's user-row id (messages.id, uuid) — the first row stamped
    with this turn_id. Serves the `complete` event's msg_id field so the
    desktop can back-annotate its optimistic user bubble and the turn is
    deletable immediately (no refetch needed)."""
    row = get_db().execute(
        "SELECT id FROM messages WHERE session_key = ? AND turn_id = ? "
        "AND role = 'user' AND content NOT LIKE ? ORDER BY ord LIMIT 1",
        (session_key, turn_id, INTERNAL_USER_PREFIX + "%"),
    ).fetchone()
    return row["id"] if row else None


def delete_turn_span(session_key: str, user_msg_id: str) -> int:
    """Delete ONE turn: the user row ``user_msg_id``, its assistant/tool rows,
    and everything up to (but NOT including) the NEXT real user row — a
    user+agent exchange is the minimal delete unit (history delete UI). Turns
    with no following user row delete to the end (equivalent to truncating
    from that row). Internal nudge rows (``[系统提示]``-prefixed user rows)
    do NOT bound the span — they belong to the turn they ride in. Returns the
    deleted row count; 0 (warning logged) for unknown ids.
    """
    db = get_db()
    conv_rows = db.execute(
        "SELECT id, role, content, session_id, turn_id FROM messages "
        "WHERE session_key = ? OR session_id IN (SELECT session_id FROM sessions "
        "WHERE session_key = ?) ORDER BY ord",
        (session_key, session_key),
    ).fetchall()
    start = next((idx for idx, r in enumerate(conv_rows)
                  if r["id"] == user_msg_id), None)
    if start is None:
        logger.warning("delete_turn_span: user row %r not found "
                       "(session_key=%s) — deleted nothing", user_msg_id, session_key)
        return 0
    end = len(conv_rows)  # default: to the end
    for idx in range(start + 1, len(conv_rows)):
        r = conv_rows[idx]
        if (r["role"] == "user"
                and not (r["content"] or "").startswith(INTERNAL_USER_PREFIX)):
            end = idx
            break
    dead = conv_rows[start:end]
    if not dead:
        return 0
    dead_ids = [d["id"] for d in dead]
    affected_session_ids = {d["session_id"] for d in dead}
    with db.transaction():
        ph = ",".join("?" * len(dead_ids))
        cur = db.execute(f"DELETE FROM messages WHERE id IN ({ph})", dead_ids)
        delete_meta(dead_ids)
        dead_set = set(dead_ids)
        for comp in compactions_for_session_key(session_key):
            if (comp["session_id"] in affected_session_ids
                    and (comp["head_end_id"] in dead_set
                         or comp["tail_start_id"] in dead_set)):
                delete_compaction(comp["id"])
        dead_turns = {d["turn_id"] for d in dead if d["turn_id"]}
        if dead_turns:
            pht = ",".join("?" * len(dead_turns))
            db.execute(
                f"DELETE FROM turn_traces WHERE turn_id IN ({pht})",
                list(dead_turns))
    return cur.rowcount


def load_messages(session_id: str) -> list[dict]:
    """Load all messages for a session in order.

    Each dict carries ``_id`` (the row's stable uuid) — append_messages
    uses it to skip already-persisted rows, and ``load_context_messages``
    uses it to place compaction anchors. ``_prepare_api_messages`` strips
    underscore keys, so the API request shape is unaffected.

    Meta annotations (``reasoning``/``usage``/``attachments``) come back as
    underscore-prefixed internal keys — without the reload, append would
    duplicate rows whose meta annotations were written once at creation.
    ``_prepare_api_messages`` strips underscore keys (after re-injecting the
    attachment hint block), so the API request shape is unaffected.
    ``approval`` is NOT returned — it is human-facing audit data; the model
    never sees it (content stays pure tool output).
    """
    rows = get_db().execute(
        "SELECT m.id, m.role, m.content, m.tool_calls, m.tool_call_id, "
        "mt.reasoning, mt.usage, mt.attachments, mt.children FROM messages m "
        "LEFT JOIN message_meta mt ON mt.message_id = m.id "
        "WHERE m.session_id = ? ORDER BY m.ord",
        (session_id,),
    ).fetchall()
    messages = []
    for r in rows:
        role = r["role"]
        content = r["content"]
        tool_calls_json = r["tool_calls"]
        tool_call_id = r["tool_call_id"]
        reasoning = r["reasoning"]
        usage_json = r["usage"]
        att_json = r["attachments"]
        children_json = r["children"]
        msg = {"role": role, "_id": r["id"]}
        if content is not None:
            msg["content"] = content
        if tool_calls_json:
            try:
                msg["tool_calls"] = json.loads(tool_calls_json)
            except json.JSONDecodeError:
                pass
        if tool_call_id:
            msg["tool_call_id"] = tool_call_id
        if reasoning:
            msg["_reasoning"] = reasoning
        if usage_json:
            try:
                msg["_usage"] = json.loads(usage_json)
            except json.JSONDecodeError:
                pass
        if att_json:
            try:
                msg["_attachments"] = json.loads(att_json)
            except json.JSONDecodeError:
                pass
        if children_json:
            try:
                msg["_children"] = json.loads(children_json)
            except json.JSONDecodeError:
                pass
        if role == "assistant" and not content and not tool_calls_json:
            continue
        messages.append(msg)
    return messages


def load_context_messages(session_id: str) -> list[dict]:
    """The MODEL's view of a session: raw rows with the newest compaction
    applied — head rows + one synthetic summary message + tail rows. The
    summary message exists only in this list (no messages row); the desk-
    top reads raw rows via load_transcript, so both views share one store.

    A compaction whose anchors no longer resolve (its round was truncated)
    is deleted and the full history returned — next trigger re-compacts.
    """
    rows = load_messages(session_id)
    comp = latest_compaction(session_id)
    if not comp:
        return rows
    ids = [m.get("_id") for m in rows]
    try:
        head_end = len(ids) - 1 - ids[::-1].index(comp["head_end_id"])
        tail_start = ids.index(comp["tail_start_id"])
    except ValueError:
        logger.warning("load_context_messages: compaction %s anchors stale "
                       "(session %s) — dropping, full view returned",
                       comp["id"], session_id)
        delete_compaction(comp["id"])
        get_db().commit()
        return rows
    if tail_start <= head_end:
        delete_compaction(comp["id"])
        get_db().commit()
        return rows
    summary = {"role": comp["summary_role"], "content": comp["summary"],
               "_compaction": True}
    head, tail = rows[:head_end + 1], rows[tail_start:]
    # Records written before tail-boundary alignment (or any future drift)
    # can anchor the tail on a tool result whose invoking assistant sits in
    # the summarized middle — an orphan tool message strict providers
    # reject with 400. Rows are append-ordered, so a tool row at the tail
    # opening is always one of those; strip it from the view (raw rows and
    # the record stay untouched — next trigger re-compacts).
    orphaned = 0
    while tail and tail[0].get("role") == "tool":
        tail.pop(0)
        orphaned += 1
    if orphaned:
        logger.warning("load_context_messages: compaction %s tail opened on "
                       "%d orphan tool result(s) — stripped from view",
                       comp["id"], orphaned)
    return head + [summary] + tail


def count_user_turns(session_id: str) -> int:
    """Real user messages in a session round (internal nudges and empty
    rows excluded) — the memory-extraction interval's 'turn' unit."""
    row = get_db().execute(
        "SELECT COUNT(*) FROM messages WHERE session_id = ? AND role = 'user' "
        "AND content IS NOT NULL AND TRIM(content) != '' "
        "AND content NOT LIKE ?",
        (session_id, INTERNAL_USER_PREFIX + "%")).fetchone()
    return int(row[0]) if row else 0


def last_user_text(session_id: str) -> str:
    """The latest real user text in a session round ('' when none)."""
    row = get_db().execute(
        "SELECT content FROM messages WHERE session_id = ? AND role = 'user' "
        "AND content IS NOT NULL AND TRIM(content) != '' "
        "AND content NOT LIKE ? ORDER BY ord DESC LIMIT 1",
        (session_id, INTERNAL_USER_PREFIX + "%")).fetchone()
    return (row["content"] or "") if row else ""


def _row_to_display(r) -> dict:
    msg = {"id": r["id"], "role": r["role"], "session_id": r["session_id"]}
    if r["created_at"]:
        msg["created_at"] = r["created_at"]
    if r["turn_id"]:
        msg["turn_id"] = r["turn_id"]
    if r["tool_goal"]:
        msg["tool_goal"] = r["tool_goal"]
    content = r["content"]
    tool_calls_json = r["tool_calls"]
    tool_call_id = r["tool_call_id"]
    reasoning = r["reasoning"]
    usage_json = r["usage"]
    att_json = r["attachments"]
    del_json = r["deliveries"]
    approval_json = r["approval"]
    children_json = r["children"]
    if content is not None:
        msg["content"] = content
    if tool_calls_json:
        try:
            msg["tool_calls"] = json.loads(tool_calls_json)
        except json.JSONDecodeError:
            pass
    if tool_call_id:
        msg["tool_call_id"] = tool_call_id
    if reasoning:
        msg["reasoning"] = reasoning
    if usage_json:
        try:
            msg["usage"] = json.loads(usage_json)
        except json.JSONDecodeError:
            pass
    if att_json:
        try:
            msg["attachments"] = json.loads(att_json)
        except json.JSONDecodeError:
            pass
    if del_json:
        try:
            msg["deliveries"] = json.loads(del_json)
        except json.JSONDecodeError:
            pass
    if approval_json:
        try:
            msg["approval"] = json.loads(approval_json)
        except json.JSONDecodeError:
            pass
    if children_json:
        try:
            msg["children"] = json.loads(children_json)
        except json.JSONDecodeError:
            pass
    if msg["role"] == "assistant" and not content and not tool_calls_json:
        return None
    return msg


def load_messages_with_id(session_id: str) -> list[dict]:
    """Like ``load_messages``, but includes each row's stable uuid ``id``.
    Used only by display paths (serve history/trace) that need a stable
    per-message key to lazy-fetch tool-call detail.

    ``load_messages`` itself MUST stay field-compatible with the OpenAI
    message shape — ``agent.py`` rebuilds the model's conversation history
    from it, so it cannot gain an ``id`` field (that would leak into the
    API request). This sibling method exists so display concerns don't
    contaminate the model-facing shape.
    """
    rows = get_db().execute(
        "SELECT m.id, m.role, m.content, m.tool_calls, m.tool_call_id, "
        "mt.reasoning, mt.usage, m.created_at, m.session_id, mt.attachments, mt.approval, mt.deliveries, mt.children, m.turn_id, m.tool_goal "
        "FROM messages m LEFT JOIN message_meta mt ON mt.message_id = m.id "
        "WHERE m.session_id = ? ORDER BY m.ord",
        (session_id,),
    ).fetchall()
    return _rows_to_display(rows)


def load_transcript(session_key: str) -> list[dict]:
    """A conversation's display rows across ALL reset rounds, in row order
    (``ord``). The transcript view is per-conversation; the agent context
    stays per-round (load_messages on the current session_id)."""
    rows = get_db().execute(
        "SELECT m.id, m.role, m.content, m.tool_calls, m.tool_call_id, "
        "mt.reasoning, mt.usage, m.created_at, m.session_id, mt.attachments, mt.approval, mt.deliveries, mt.children, m.turn_id, m.tool_goal "
        "FROM messages m LEFT JOIN message_meta mt ON mt.message_id = m.id "
        "WHERE m.session_key = ? ORDER BY m.ord",
        (session_key,),
    ).fetchall()
    return _rows_to_display(rows)


def load_transcript_bubbles(session_key: str) -> list[dict]:
    """Slim variant of load_transcript for the conversation-bubble view:
    the fold (_reshape_history) never uses tool-row content and only needs
    "has reasoning", so those columns are truncated in SQL. A long
    conversation's tool results and thinking text are tens of MB that
    would otherwise be fetched, parsed and thrown away on every history
    load — the 12s /convs/{id}/messages report. Trace views
    (get_trace/_child_events) need the full text and stay on
    load_transcript.
    """
    rows = get_db().execute(
        "SELECT m.id, m.role, "
        "CASE WHEN m.role = 'tool' THEN NULL ELSE m.content END AS content, "
        "m.tool_calls, m.tool_call_id, "
        "CASE WHEN mt.reasoning IS NULL THEN NULL ELSE substr(mt.reasoning, 1, 1) END AS reasoning, "
        "mt.usage, m.created_at, m.session_id, mt.attachments, mt.approval, mt.deliveries, mt.children, m.turn_id, "
        "CASE WHEN m.role = 'tool' THEN m.tool_goal END AS tool_goal "
        "FROM messages m LEFT JOIN message_meta mt ON mt.message_id = m.id "
        "WHERE m.session_key = ? ORDER BY m.ord",
        (session_key,),
    ).fetchall()
    return _rows_to_display(rows)


def _rows_to_display(rows) -> list[dict]:
    out = []
    for r in rows:
        msg = _row_to_display(r)
        if msg is not None:
            out.append(msg)
    return out


def set_last_assistant_usage(session_id: str, usage: dict) -> None:
    """Write per-turn token usage to the turn's final assistant row's meta.

    ``_log_turn_usage`` runs after the turn's last assistant message is
    persisted, so "newest assistant row in this session" is exactly the
    turn the usage belongs to. A turn with zero model calls never writes.
    """
    row = get_db().execute(
        "SELECT id FROM messages WHERE session_id = ? AND role = 'assistant' "
        "ORDER BY ord DESC LIMIT 1",
        (session_id,),
    ).fetchone()
    if row is None:
        return
    get_db().execute(
        "INSERT INTO message_meta (message_id, usage) VALUES (?, ?) "
        "ON CONFLICT(message_id) DO UPDATE SET usage = excluded.usage",
        (row["id"], json.dumps(usage, ensure_ascii=False)),
    )
    get_db().commit()


def add_compaction(session_id: str, head_end_id: str,
                   tail_start_id: str, summary: str,
                   summary_role: str = "user") -> str:
    """Record one compression: rows between the anchors are replaced by
    ``summary`` in the model's view only. Messages rows stay untouched."""
    cid = uuid.uuid4().hex
    get_db().execute(
        "INSERT INTO compactions (id, session_id, head_end_id, tail_start_id, "
        "summary, summary_role, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (cid, session_id, head_end_id, tail_start_id, summary,
         summary_role, _now()))
    get_db().commit()
    return cid


def latest_compaction(session_id: str) -> Optional[dict]:
    row = get_db().execute(
        "SELECT id, head_end_id, tail_start_id, summary, summary_role "
        "FROM compactions WHERE session_id = ? "
        "ORDER BY created_at DESC LIMIT 1", (session_id,)).fetchone()
    if not row:
        return None
    return {"id": row["id"], "head_end_id": row["head_end_id"],
            "tail_start_id": row["tail_start_id"], "summary": row["summary"],
            "summary_role": row["summary_role"] or "user"}


def compactions_for_session(session_id: str) -> list[dict]:
    rows = get_db().execute(
        "SELECT id, head_end_id, tail_start_id, summary, summary_role, created_at "
        "FROM compactions WHERE session_id = ? ORDER BY created_at",
        (session_id,)).fetchall()
    return [{"id": r["id"], "head_end_id": r["head_end_id"],
             "tail_start_id": r["tail_start_id"], "summary": r["summary"],
             "summary_role": r["summary_role"] or "user",
             "created_at": r["created_at"]} for r in rows]


def compactions_for_session_key(session_key: str) -> list[dict]:
    """All compactions for every round of a session (all session_ids)."""
    rows = get_db().execute(
        "SELECT id, session_id, head_end_id, tail_start_id, summary, "
        "summary_role, created_at FROM compactions WHERE session_id IN ("
        "SELECT session_id FROM messages WHERE session_key = ?) "
        "ORDER BY session_id, created_at",
        (session_key,)).fetchall()
    return [{"id": r["id"], "session_id": r["session_id"],
             "head_end_id": r["head_end_id"], "tail_start_id": r["tail_start_id"],
             "summary": r["summary"], "summary_role": r["summary_role"] or "user",
             "created_at": r["created_at"]} for r in rows]


def delete_compaction(compaction_id: str) -> None:
    """Commit-free deletion (caller owns the commit timing) — same contract
    as delete_meta. The read-path caller (load_context_messages) commits
    itself; transactional callers fold it into their own unit."""
    get_db().execute("DELETE FROM compactions WHERE id = ?", (compaction_id,))


def delete_meta(message_ids: list[str]) -> None:
    """Sweep meta rows of deleted messages (caller owns the commit timing)."""
    if not message_ids:
        return
    ph = ",".join("?" * len(message_ids))
    get_db().execute(f"DELETE FROM message_meta WHERE message_id IN ({ph})",
                     message_ids)


def rewrite_messages(session_id: str, messages: list[dict]) -> None:
    """Append not-yet-persisted rows from ``messages`` — append-only.

    History is never rewritten or deleted here (only truncate/delete
    sessions remove rows). The agent loop calls this after every iteration
    with the full list; rows loaded from the DB carry ``_id`` and are
    skipped, so only genuinely new tail rows get INSERTed. A context
    compaction shrinks the in-memory list (head + synthetic summary +
    tail) but no messages row is removed — the summary lives in the
    compactions table, and the next append re-converges because every
    historical row still matches by ``_id``.

    system rows are NOT persisted: the prompt is rebuilt every turn from
    code/config/skills and re-inserted at the API-boundary copy's head
    (agent.run_turn). Meta annotations (``_reasoning``/``_usage``/
    ``_attachments``) go to message_meta, written once at row creation.
    Tool rows carrying an ``approval_record`` in their result JSON have it
    stripped here into message_meta.approval — content stays pure tool
    output (the model-facing rejection error TEXT remains in content; only
    the human-facing verdict moves to meta).

    The compaction summary row (marked ``_compaction``) is skipped: it has
    no row of its own.
    """
    from core.session import session_store
    messages = [m for m in messages if m.get("role") != "system"]
    db = get_db()
    with db.transaction():
        conv_key = session_store.session_key_of(session_id)
        next_ord = _next_ord(session_id)
        now = _now()
        inserted = False
        for msg in messages:
            if msg.get("_compaction") or msg.get("_id") or msg.get("_synthetic"):
                continue
            role = msg.get("role", "unknown")
            content = msg.get("content")
            tool_calls = json.dumps(msg["tool_calls"], ensure_ascii=False) if msg.get("tool_calls") else None
            tool_call_id = msg.get("tool_call_id")
            reasoning = msg.get("_reasoning")  # internal-only key; never sent to the API
            usage = json.dumps(msg["_usage"], ensure_ascii=False) if msg.get("_usage") else None
            atts = json.dumps(msg["_attachments"], ensure_ascii=False) if msg.get("_attachments") is not None else None
            # 审批剥离在 INSERT 之前：先洗再插一次写对（FTS 触发器随后
            # 写入的就是净 content，无 drift）。
            approval = None
            deliveries = None
            if role == "tool" and isinstance(content, str):
                content, rec = _strip_approval(content)
                if rec is not None:
                    approval = json.dumps(rec, ensure_ascii=False)
                # Media-delivery record (send_image/send_file): strip into
                # meta.deliveries AND back-write the cleaned content onto the
                # in-memory dict — the model's NEXT API call replays this row
                # from memory, so the record must not leak into it.
                stripped = _strip_delivery(content)
                if stripped is not None:
                    content, recs = stripped
                    deliveries = json.dumps(recs, ensure_ascii=False)
                    msg["content"] = content
            mid = uuid.uuid4().hex
            msg["_id"] = mid  # back-annotate so later appends skip it
            turn_id = msg.get("_turn_id")
            db.execute(
                "INSERT INTO messages (id, session_id, role, content, tool_calls, tool_call_id, tool_goal, ord, created_at, session_key, turn_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (mid, session_id, role, content, tool_calls, tool_call_id,
                 msg.get("_tool_goal"), next_ord, now, conv_key, turn_id),
            )
            next_ord += 1
            children = json.dumps(msg["_children"], ensure_ascii=False) \
                if msg.get("_children") else None
            if reasoning is not None or usage is not None or atts is not None \
                    or approval is not None or children is not None \
                    or deliveries is not None:
                db.execute(
                    "INSERT INTO message_meta (message_id, reasoning, usage, attachments, approval, children, deliveries, created_at, turn_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (mid, reasoning, usage, atts, approval, children, deliveries, now, turn_id),
                )
            inserted = True
        # commit happens on transaction exit; nothing to commit when the
        # list carried no new rows — a no-op commit is harmless
