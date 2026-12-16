"""Session domain types and pure helpers - no storage concerns."""
import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional


def _now() -> str:
    return datetime.now().isoformat()


def _now_dt() -> datetime:
    return datetime.now()


INTERNAL_USER_PREFIX = "[系统提示]"  # agent-internal user rows (loop nudges) — never user intent


@dataclass
class SessionSource:
    """Describes where a message originated from.

    Used to:
    1. Generate a deterministic session key
    2. Route responses back to the right place
    3. Track origin for scheduled task delivery
    """
    platform: str
    chat_id: str
    chat_name: Optional[str] = None
    chat_type: str = "dm"      # "dm", "group", "channel", "thread"
    user_id: Optional[str] = None
    user_name: Optional[str] = None
    thread_id: Optional[str] = None  # Sub-topic (Telegram topics, Discord threads, etc.)

    def to_dict(self) -> dict:
        return {
            "platform": self.platform,
            "chat_id": self.chat_id,
            "chat_name": self.chat_name,
            "chat_type": self.chat_type,
            "user_id": self.user_id,
            "user_name": self.user_name,
            "thread_id": self.thread_id,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "SessionSource":
        return cls(
            platform=data["platform"],
            chat_id=str(data["chat_id"]),
            chat_name=data.get("chat_name"),
            chat_type=data.get("chat_type", "dm"),
            user_id=data.get("user_id"),
            user_name=data.get("user_name"),
            thread_id=data.get("thread_id"),
        )


def build_session_key(
    source: SessionSource,
    group_sessions_per_user: bool = True,
    thread_sessions_per_user: bool = False,
) -> str:
    """Build a deterministic session key from a message source.

    DM rules:
      - DMs include chat_id when present, isolating each private conversation.
      - thread_id further differentiates threaded DMs within the same chat.
      - Without chat_id, thread_id is used as a best-effort fallback.
      - Without thread_id or chat_id, DMs share a single session.

    Group/channel rules:
      - chat_id identifies the parent group/channel.
      - user_id isolates participants within that parent chat when
        ``group_sessions_per_user`` is enabled.
      - thread_id differentiates threads within the parent chat.  When
        ``thread_sessions_per_user`` is False (default), threads are *shared*
        across all participants — user_id is NOT appended, so every user in
        the thread shares a single session.
      - Without identifiers, messages fall back to one session per platform/chat_type.
    """
    platform = source.platform
    if source.chat_type == "dm":
        if source.chat_id:
            if source.thread_id:
                return f"agent:main:{platform}:dm:{source.chat_id}:{source.thread_id}"
            return f"agent:main:{platform}:dm:{source.chat_id}"
        if source.thread_id:
            return f"agent:main:{platform}:dm:{source.thread_id}"
        return f"agent:main:{platform}:dm"

    participant_id = source.user_id
    key_parts = ["agent:main", platform, source.chat_type]

    if source.chat_id:
        key_parts.append(source.chat_id)
    if source.thread_id:
        key_parts.append(source.thread_id)

    # In threads, default to shared sessions (all participants see the same
    # conversation). Per-user isolation only applies when explicitly enabled
    # via thread_sessions_per_user, or when there is no thread (regular group).
    isolate_user = group_sessions_per_user
    if source.thread_id and not thread_sessions_per_user:
        isolate_user = False

    if isolate_user and participant_id:
        key_parts.append(str(participant_id))

    return ":".join(key_parts)


@dataclass
class ResetPolicy:
    """Determines when a session should auto-reset."""
    mode: str = "none"           # "idle", "daily", "both", "none"
    idle_minutes: int = 1440     # 24 hours
    daily_reset_hour: int = 4    # 4 AM local time

    def should_reset(self, updated_at: datetime,
                     now: Optional[datetime] = None) -> Optional[str]:
        """Check if a session should be reset.

        Returns the reset reason ("idle" or "daily") if reset is needed, or None.
        """
        if not now:
            now = _now_dt()

        if self.mode == "none":
            return None

        if self.mode in ("idle", "both"):
            idle_deadline = updated_at + timedelta(minutes=self.idle_minutes)
            if now > idle_deadline:
                return "idle"

        if self.mode in ("daily", "both"):
            today_reset = now.replace(
                hour=self.daily_reset_hour,
                minute=0, second=0, microsecond=0,
            )
            if now.hour < self.daily_reset_hour:
                today_reset -= timedelta(days=1)
            if updated_at < today_reset:
                return "daily"

        return None


def load_reset_policy(config: dict) -> ResetPolicy:
    """Load the (unified, all-endpoint) reset policy from config.

    Config structure (in config.yaml):
        session:
          default_reset: none
          idle_minutes: 1440
          daily_reset_hour: 4
    """
    session_cfg = config.get("session", {}) or {}
    return ResetPolicy(
        mode=session_cfg.get("default_reset", "none"),
        idle_minutes=session_cfg.get("idle_minutes", 1440),
        daily_reset_hour=session_cfg.get("daily_reset_hour", 4),
    )


@dataclass
class SessionEntry:
    """Entry in the session store — maps session_key to current session_id.

    Deliberately carries no origin/platform fields: where a conversation
    STARTED is endpoint-side state (each entrypoint holds or maps its own
    conv identifier → session_key); the store only knows conversations by
    key and rounds by session_id."""
    session_key: str
    session_id: str
    created_at: str        # ISO format
    updated_at: str        # ISO format
    was_auto_reset: bool = False
    auto_reset_reason: Optional[str] = None   # "idle" or "daily"
    kind: str = "user"                        # user | cron | delegate | subagent
    workspace_id: Optional[str] = None        # FK → workspaces.id (user-maintained binding)

    def to_dict(self) -> dict:
        return {
            "session_key": self.session_key,
            "session_id": self.session_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "was_auto_reset": self.was_auto_reset,
            "auto_reset_reason": self.auto_reset_reason,
            "kind": self.kind,
            "workspace_id": self.workspace_id,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "SessionEntry":
        return cls(
            session_key=data["session_key"],
            session_id=data["session_id"],
            created_at=data["created_at"],
            updated_at=data["updated_at"],
            was_auto_reset=data.get("was_auto_reset", False),
            auto_reset_reason=data.get("auto_reset_reason"),
        )


def _strip_approval(content: str) -> tuple[str, dict | None]:
    """从 tool 结果 JSON 中剥离审批痕迹，返回 (净 content, 决议 record)。

    两条来源统一成 record：dispatch 的 ``approval_record``（完整判决）与
    legacy ``approval`` 摘要字符串（早期拒绝路径，补 decision=rejected）。
    无审批痕迹时原样返回 (content, None)。必须在 INSERT 之前调用——先洗
    再插一次写对；INSERT 触发器已把 content 写进 FTS，落库后再 UPDATE 洗净
    会让 FTS 留脏值且行数对账发现不了（索引与数据不一致）。
    """
    if "approval_record" not in content and '"approval"' not in content:
        return content, None
    try:
        data = json.loads(content)
    except ValueError:
        return content, None
    if not isinstance(data, dict):
        return content, None
    rec = data.get("approval_record")
    if not isinstance(rec, dict):
        summary = data.get("approval")
        rec = {"decision": "rejected", "summary": summary} \
            if isinstance(summary, str) else None
    data.pop("approval_record", None)
    data.pop("approval", None)
    return json.dumps(data, ensure_ascii=False), rec


def _strip_delivery(content: str) -> "tuple[str, list | None] | None":
    """从 tool 结果 JSON 中剥离媒体投递记录，返回 (净 content, records) 或
    ``(content, None)``（无投递痕迹时）。

    send_image/send_file 的成功结果携带 ``_delivery`` = {kind, path, caption}
    （handler 注入）。剥离成 meta.deliveries 数组记录；键以下划线开头——
    模型 API 视图不应长期看到它，rewrite 洗净后回写内存 dict，下一轮请求
    即为净 content。与 _strip_approval 同款约束：必须 INSERT 之前洗
    （FTS 触发器同批写净值）。"""
    if "_delivery" not in content:
        return None
    try:
        data = json.loads(content)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    rec = data.pop("_delivery", None)
    if not isinstance(rec, dict) or not rec.get("path"):
        # Malformed record: still STRIP the key — leaving it in content would
        # replay the internal key to the model on every later turn (the leak
        # this whole pipeline exists to prevent). Log and return no records.
        import logging
        logging.getLogger(__name__).warning(
            "_strip_delivery: malformed _delivery record dropped: %r", rec)
        return json.dumps(data, ensure_ascii=False), None
    cleaned = json.dumps(data, ensure_ascii=False)
    return cleaned, [{"kind": rec.get("kind") or "file",
                      "path": rec["path"],
                      "caption": rec.get("caption") or ""}]
