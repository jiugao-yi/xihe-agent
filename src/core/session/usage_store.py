"""usage_daily - per-day token accounting (subject-partitioned)."""
from core.session._base import get_db
from core.session._types import _now


def upsert_usage_daily(day: str, model: str, prompt: int, completion: int,
                       total: int, calls: int,
                       subject_id: str = "local") -> None:
    db = get_db()
    with db.transaction():
        db.execute(
            "INSERT INTO usage_daily (day, subject_id, model, prompt_tokens, completion_tokens, total_tokens, calls, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(day, subject_id, model) DO UPDATE SET "
            "prompt_tokens = prompt_tokens + excluded.prompt_tokens, "
            "completion_tokens = completion_tokens + excluded.completion_tokens, "
            "total_tokens = total_tokens + excluded.total_tokens, "
            "calls = calls + excluded.calls",
            (day, subject_id, model, prompt, completion, total, calls, _now()))
