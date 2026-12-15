# -*- coding: utf-8 -*-
"""一次性修复：message_meta 化石列位数据（历史写入路径列序错位的残留）。

三族化石（先备份再修，幂等）：
  族1  children=时间戳、created_at=NULL        → created_at=时间戳, children=NULL
  族2  attachments=approvalJSON（tool 行）      → approval=该JSON, attachments=NULL
       （同批 children=时间戳按族1规则处理）
  族3  approval=children数组（三列循环错位）    → children=该数组, created_at=children
       原时间戳, approval=NULL

修复依据：各列语义按 0054 分类标准（0082 批次审计发现——历史 rewrite 路径
列序错位 bug 的残留，11-26 起写入路径已修复，无新增）。
"""
import sqlite3
import sys

DB = r"C:\Users\zzmao\.xihe-agent\sessions\sessions.db"


def main() -> int:
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    import os
    backup = DB + ".bak-meta-fossil"
    if not os.path.exists(backup):
        src = sqlite3.connect(DB)
        dst = sqlite3.connect(backup)
        src.backup(dst)
        dst.close()
        src.close()
        print(f"backup: {backup}")

    # 族3 先修（三列循环），否则族1/族2 的谓词会漏掉这些行
    c.execute("""
        UPDATE message_meta SET
            created_at = children,
            children = approval,
            approval = NULL
        WHERE approval LIKE '[%'
          AND children NOT LIKE '[%'
          AND created_at IS NULL
          AND children LIKE '2%'
    """)
    print("族3 (approval=children数组 三列循环):", c.total_changes)

    # 族2：attachments=approvalJSON → approval, attachments=NULL（tool 行）
    c.execute("""
        UPDATE message_meta SET
            approval = attachments,
            attachments = NULL
        WHERE attachments LIKE '{"decision%'
          AND approval IS NULL
    """)
    print("族2 (attachments=approvalJSON):", c.total_changes)

    # 族1：children=时间戳 → created_at, children=NULL
    c.execute("""
        UPDATE message_meta SET
            created_at = children,
            children = NULL
        WHERE children NOT LIKE '[%'
          AND children LIKE '2%'
          AND created_at IS NULL
    """)
    print("族1 (children=时间戳):", c.total_changes)
    c.commit()

    # 残留对账
    bad = c.execute("""
        SELECT
          SUM(CASE WHEN children IS NOT NULL AND children NOT LIKE '[%' THEN 1 ELSE 0 END) as bad_children,
          SUM(CASE WHEN approval IS NOT NULL AND approval NOT LIKE '{%' THEN 1 ELSE 0 END) as bad_approval,
          SUM(CASE WHEN attachments IS NOT NULL AND attachments NOT LIKE '[%' AND attachments NOT LIKE '{%' THEN 1 ELSE 0 END) as bad_attachments,
          SUM(CASE WHEN created_at IS NULL THEN 1 ELSE 0 END) as null_created
        FROM message_meta
    """).fetchone()
    print(f"残留对账: bad_children={bad['bad_children']} bad_approval={bad['bad_approval']} "
          f"bad_attachments={bad['bad_attachments']} null_created={bad['null_created']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
