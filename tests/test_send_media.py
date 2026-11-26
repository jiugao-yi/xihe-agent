"""L1 — pending media buckets: concurrent turns never take each other's media.

Regression for the cross-chat misdelivery bug: the pending queue used to be
one process-wide list, so whichever conversation's turn ended first drained
the other's queued images/files into its own chat. Buckets are keyed by
chat_id (the delivery target) so delegate/specialist children — whose session
key differs from the parent conversation — still deliver into the parent's
chat bucket that the end-of-turn drain reads.
"""
from tools.send_message_tool import _queue_pending_media, get_pending_media


def test_buckets_are_per_conversation():
    _queue_pending_media("chat-a", {"type": "image", "path": "/a.png"})
    _queue_pending_media("chat-b", {"type": "file", "path": "/b.pdf"})

    # chat-b's turn ends first: it drains ONLY its own bucket
    assert get_pending_media("chat-b") == [{"type": "file", "path": "/b.pdf"}]
    assert get_pending_media("chat-a") == [{"type": "image", "path": "/a.png"}]
    # drain is destructive
    assert get_pending_media("chat-a") == []


def test_child_session_shares_parent_conversation_bucket():
    # a delegate child queues via the parent conversation's chat_id (its own
    # session_key differs, but the delivery target chat is the parent's)
    _queue_pending_media("chat-parent", {"type": "image", "path": "/kid.png"})
    assert get_pending_media("chat-parent") == [{"type": "image", "path": "/kid.png"}]


def test_no_chat_id_falls_into_default_bucket():
    _queue_pending_media("", {"type": "file", "path": "/x.pdf"})
    assert get_pending_media("") == [{"type": "file", "path": "/x.pdf"}]
