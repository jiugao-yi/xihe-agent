"""Platform-message intent detection — out-of-band, before the command/turn
path. Pure functions, no IO; consumed by the platform adapters and the CLI."""

# Natural-language + slash triggers that mean "stop the running task".
# Matched against the WHOLE message (after trimming and stripping trailing
# punctuation) so they don't fire on substrings inside normal sentences like
# "停止监控" or "how do I stop a service". /stop stays the exact, guaranteed
# trigger; the phrases below are convenience shortcuts.
_STOP_PHRASES = {
    # Chinese
    "停", "停止", "停下", "停下来", "停手", "停一下",
    "停止吧", "停下吧", "停下来吧", "请停", "请停止", "请停下",
    "取消", "取消吧", "请取消", "打住",
    "中断", "终止", "中止",
    "结束", "结束吧", "请结束", "结束了",   # end / finish
    "完了", "完事", "完事儿",              # colloquial "done"
    "算了", "不要了", "别做了", "别弄了",
    # English
    "stop", "stop it", "cancel", "abort", "halt", "quit",
    "done", "finish", "finished",
    "never mind", "nevermind", "nvm",
}


def is_stop_intent(text: str) -> bool:
    """True if `text` asks to stop the running task.

    Recognizes the /stop and /cancel slash commands, or a short natural-
    language phrase (停 / 停止 / 取消 / stop / cancel / ...). Matched against
    the whole message (after trimming and stripping trailing punctuation) so
    ordinary sentences containing these words don't trigger.
    """
    if not text or not text.strip():
        return False
    t = text.strip()
    head = t.split(maxsplit=1)[0].lower()
    if head in ("/stop", "/cancel"):
        return True
    return t.rstrip("。.!！?？~…,，;；").strip().lower() in _STOP_PHRASES
