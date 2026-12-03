# -*- coding: utf-8 -*-
"""L0 — 协议帧快照契约：serve_client 构造器产出的帧与权威样例逐字段一致。

快照文件（tests/protocol_snapshots.json）是 Python 构造器与桌面 TS 侧
（serveClient.ts 帧构造区）共同对齐的字段集——改任一侧帧结构必须同步
本文件 + 对端消费方。防 M1 类 conv_id 契约漂移重演。
"""
import json
from pathlib import Path

import pytest

from core.protocols import serve_client as sc

SNAP = json.loads(
    Path(__file__).parent.joinpath("protocol_snapshots.json").read_text(encoding="utf-8"))


def snap(name):
    return SNAP[name]


def test_send_frame_matches_snapshot():
    assert sc.send_frame("agent:main:cli:dm:s1", "hello") == snap("send")


def test_send_frame_plan_extra():
    assert sc.send_frame("agent:main:cli:dm:s1", "hello", plan=True) == snap("send.plan")


def test_attach_frame_variants():
    assert sc.attach_frame("agent:main:cli:dm:s1") == snap("attach")
    assert sc.attach_frame("agent:main:serve:dm:s2", last_seq=41,
                           subscribe=["agent:main:serve:dm:s2"]) == snap("attach.resume")


def test_subscribe_unsubscribe_frames():
    assert sc.subscribe_frame("agent:main:serve:dm:s2") == snap("subscribe")
    assert sc.unsubscribe_frame("agent:main:serve:dm:s2") == snap("unsubscribe")


def test_approve_frame_variants():
    key = "agent:main:serve:dm:s2"
    assert sc.approve_frame(key, "approval-ab12", approved=True) == snap("approve")
    assert sc.approve_frame(key, "approval-ab12", approved=True,
                            always=True) == snap("approve.always")
    assert sc.approve_frame(key, "approval-ab12", approved=False) == snap("approve.reject")


def test_clarify_frame_matches_snapshot():
    assert sc.clarify_frame("agent:main:serve:dm:s2", "clarify-cd34",
                            "方案A") == snap("clarify")


def test_steer_interrupt_frames():
    assert sc.steer_frame("agent:main:serve:dm:s2", "换个方向") == snap("steer")
    assert sc.interrupt_frame("agent:main:serve:dm:s2") == snap("interrupt")


def test_bridge_attach_frame_matches_snapshot():
    assert sc.bridge_attach_frame("wecom", "wecom") == snap("bridge_attach")


def test_snapshot_covers_every_public_constructor():
    """快照必须覆盖 serve_client 全部公开帧构造器——新增构造器必须同步样例。"""
    constructors = [n for n in dir(sc) if n.endswith("_frame")
                    and n != "encode_frame"]  # codec 函数，非帧构造器
    covered = {n.replace(".always", "").replace(".reject", "").replace(".plan", "")
               for n in SNAP if not n.startswith("_")}
    # send/attach/approve 有变体键，映射到构造器名
    for ctor in constructors:
        base = ctor[:-len("_frame")]
        assert base in covered, f"constructor {ctor} has no snapshot"
