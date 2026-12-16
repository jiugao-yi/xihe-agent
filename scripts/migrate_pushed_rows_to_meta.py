# -*- coding: utf-8 -*-
"""一次性迁移：投递行 → tool 行 meta.deliveries + 删除投递行。

历史形态（0082 中期）：send_image/send_file 的推送以 role='assistant' +
meta.attachments 的独立行落库（"落库即达"契约的旧物理形态）。该形态把渲染
数据混进对话流（0054 分类标准违例），引发折叠拆条/模型上下文污染等三连补丁。

新形态：媒体投递记录随 send_image/send_file 的 tool 行落
meta.deliveries（handler 注入 _delivery，rewrite 剥离——approval_record
同款管线）。本脚本把存量投递行归位：
  1. 同 turn 内找承载该次投递的 tool 行（send_image/send_file 结果，路径匹配）；
  2. 把投递记录写入该 tool 行 meta.deliveries（已有则合并）；
  3. 删除投递行（messages + message_meta，FTS 触发器同步）。
找不到承载 tool 行的投递行保留不动（防御性——不丢数据）。

幂等：无可迁移行时零操作。
"""
import json
import sqlite3
import sys

DB = r"C:\Users\zzmao\.xihe-agent\sessions\sessions.db"


def main() -> int:
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    # Pre-0082 databases lack the deliveries column (the batch only shipped
    # the CREATE TABLE DDL for fresh installs) — add it first, idempotent.
    cols = [r[1] for r in c.execute("PRAGMA table_info(message_meta)")]
    if "deliveries" not in cols:
        c.execute("ALTER TABLE message_meta ADD COLUMN deliveries TEXT")
        c.commit()
        print("added column: deliveries")
    rows = c.execute(
        "SELECT m.id, m.session_key, m.turn_id, m.content, mt.attachments "
        "FROM messages m JOIN message_meta mt ON mt.message_id = m.id "
        "WHERE m.role='assistant' AND mt.attachments IS NOT NULL"
    ).fetchall()
    print(f"pushed rows to migrate: {len(rows)}")
    moved = kept = 0
    for r in rows:
        atts = json.loads(r["attachments"])
        # 承载行：同 turn 的 tool 行，其结果 JSON 里的路径与投递一致
        carrier = None
        if r["turn_id"]:
            tools = c.execute(
                "SELECT m.id, m.content, m.ord FROM messages m "
                "WHERE m.session_key=? AND m.turn_id=? AND m.role='tool' "
                "ORDER BY m.ord",
                (r["session_key"], r["turn_id"]),
            ).fetchall()
            for t in tools:
                try:
                    data = json.loads(t["content"] or "{}")
                except ValueError:
                    continue
                if not isinstance(data, dict):
                    continue
                tpath = data.get("image_path") or data.get("file_path") or data.get("path")
                if tpath and any(a.get("path") == tpath for a in atts):
                    carrier = t
                    break
        if carrier is None:
            print(f"  KEPT (no carrier tool row): ord {r['id'][:8]}")
            kept += 1
            continue
        # 写 carrier 的 meta.deliveries（合并已有）
        recs = json.loads(carrier["content"] or "{}")
        _ = recs  # carrier content is tool result JSON; deliveries go to meta
        existing = c.execute(
            "SELECT deliveries FROM message_meta WHERE message_id=?",
            (carrier["id"],),
        ).fetchone()
        cur = json.loads(existing["deliveries"]) if existing and existing["deliveries"] else []
        cur.extend({"kind": a.get("kind") or "image",
                    "path": a.get("path"),
                    "caption": (r["content"] or "")} for a in atts)
        c.execute(
            "INSERT INTO message_meta (message_id, deliveries, created_at) "
            "VALUES (?, ?, datetime('now')) "
            "ON CONFLICT(message_id) DO UPDATE SET deliveries=excluded.deliveries",
            (carrier["id"], json.dumps(cur, ensure_ascii=False)),
        )
        # 删投递行（FTS 触发器同步）
        c.execute("DELETE FROM message_meta WHERE message_id=?", (r["id"],))
        c.execute("DELETE FROM messages WHERE id=?", (r["id"],))
        moved += 1
    c.commit()
    print(f"moved: {moved}, kept (no carrier): {kept}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
