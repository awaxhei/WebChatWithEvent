"""服务端自主 tick（v9.0）：客户端关掉后生活继续走

覆盖：
1. 客户端不在场时，后台 tick 照顾最近活跃的会话：日程对齐 → 离线结算 → 自主行动
2. 客户端刚轮询/刚聊天时让位（不重复推进）；force 可强制
3. 暂停的、超过活跃窗口的旧会话不动
4. 没有可用 Key（客户端/服务端都没有）时跳过，不空转
5. 后台 tick 不允许 lead（不替不在场的人决定一起出门）
6. 日程到点会真的把她搬到安排的地点
7. TESTING 下 start() 不起线程；/api/idle 会记下客户端活动
"""
import json
import os
import sys
import time
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8")

import core.database as database  # noqa: E402

tmp = os.path.join(ROOT, ".testtmp", "tick_" + uuid.uuid4().hex[:6])
os.makedirs(tmp, exist_ok=True)
database.DB_PATH = os.path.join(tmp, "chat.db")

from app import app, db as app_db            # noqa: E402
from core.auth import generate_token         # noqa: E402
import core.locations as locations           # noqa: E402
import core.runtime as runtime               # noqa: E402
import services.server_tick as server_tick   # noqa: E402

FAILED = []


def check(name, cond, extra=""):
    print(("PASS  " if cond else "FAIL  ") + name + (f"  [{extra}]" if extra and not cond else ""))
    if not cond:
        FAILED.append(name)


class FakeLLM:
    def chat_sync(self, *a, **k):
        return "{}"


def make_conv(user, place="公寓客厅", paused=False, last_seen=None, story=600):
    conv = app_db.create_conversation(user)
    locations.ensure_defaults(app_db, conv)
    locations.switch_both(app_db, conv, place)
    app_db.add_message(conv, "user", "在吗", channel="chat", story_minutes=story)
    app_db.set_story_minutes(conv, story)
    if paused:
        app_db.set_paused(conv, True)
    app_db.touch_last_seen(conv, time.time() if last_seen is None else last_seen)
    return conv


def main():
    app.config["TESTING"] = True
    runtime.reset_for_tests()
    user = app_db.get_user("awaxhei")["id"]
    now = time.time()
    fake = FakeLLM()
    real_settle = server_tick.offline.settle
    real_maybe = server_tick.autonomy.maybe_act
    real_has_key = server_tick._has_server_key

    calls = {"settle": [], "act": [], "allow_lead": []}

    def fake_settle(db, conv_id, deepseek, now_minutes, api_key=None):
        calls["settle"].append((conv_id, now_minutes, api_key))

    def fake_act(db, conv_id, deepseek, now_minutes, context_brief, api_key=None,
                 msg_count=0, idle=False, allow_lead=True):
        calls["act"].append((conv_id, now_minutes, api_key, idle))
        calls["allow_lead"].append(allow_lead)
        return {"action": "phone", "text": "我下课了", "channel": "phone"}

    server_tick.offline.settle = fake_settle
    server_tick.autonomy.maybe_act = fake_act
    try:
        conv_active = make_conv(user, last_seen=now)
        conv_paused = make_conv(user, paused=True, last_seen=now)
        conv_old = make_conv(user, last_seen=now - 3 * 3600)

        # ── 1) 没 Key：跳过（本地 config 可能有真 Key，这里强制按没有处理）
        server_tick._has_server_key = lambda d: False
        res_empty = server_tick.tick_once(app_db, fake, now=now + 1)
        check("没有可用 Key 时跳过", res_empty == [] and not calls["act"],
              f"{res_empty} / {calls['act']}")
        server_tick._has_server_key = real_has_key

        # ── 2) 有 Key：活跃会话被照顾（先离线结算，再自主行动）
        runtime.remember_key(user, "test-key")
        res = server_tick.tick_once(app_db, fake, now=now + 2)
        ids = [r["conv_id"] for r in res]
        check("活跃会话被后台照顾", ids == [conv_active], str(ids))
        check("暂停/旧会话不动",
              conv_paused not in ids and conv_old not in ids, str(ids))
        check("一次 tick 先结算再主动",
              len(calls["settle"]) == 1 and len(calls["act"]) == 1
              and calls["settle"][0][0] == conv_active
              and calls["act"][0][0] == conv_active,
              f"{calls['settle']} / {calls['act']}")
        check("后台 tick 用缓存的用户 Key", calls["act"][0][2] == "test-key",
              str(calls["act"][0]))
        check("后台 tick 以 idle 模式询问", calls["act"][0][3] is True,
              str(calls["act"][0]))
        check("后台 tick 不允许 lead", calls["allow_lead"] == [False],
              str(calls["allow_lead"]))
        check("结果里带她的自主行动",
              res and res[0]["acted"].get("action") == "phone", str(res))

        # ── 3) 客户端刚轮询过：让位
        calls["act"].clear()
        runtime.touch_client(conv_active, now + 3)
        res_skip = server_tick.tick_once(app_db, fake, now=now + 5)
        check("客户端刚活动过后台让位", res_skip == [] and not calls["act"],
              f"{res_skip} / {calls['act']}")
        # 强制可忽略（测试/手动触发）
        res_force = server_tick.tick_once(app_db, fake, now=now + 5, force=True)
        check("force 可强制 tick", [r["conv_id"] for r in res_force] == [conv_active],
              str(res_force))
        check("force 仍不惊动暂停/旧会话",
              conv_paused not in [r["conv_id"] for r in res_force]
              and conv_old not in [r["conv_id"] for r in res_force])

        # ── 4) 日程到点 → 真的搬到安排的地点
        runtime.reset_for_tests()
        runtime.remember_key(user, "test-key")
        calls["act"].clear()
        conv_sched = make_conv(user, place="公寓客厅", last_seen=now + 10, story=600)
        app_db.set_player_location(conv_sched, "厨房")
        sched_payload = {
            "yuxia": [
                {"start": 540, "end": 720, "activity": "上课摸鱼", "location": "大学教室",
                 "reply": "busy", "enterable": False, "tag": "class"},
                {"start": 720, "end": 1440, "activity": "没课", "location": "公寓客厅",
                 "reply": "free", "enterable": True, "tag": "free"},
            ],
            "qingmei": [],
        }
        app_db.set_day_schedule(conv_sched, 0, json.dumps(sched_payload, ensure_ascii=False))
        res_sched = server_tick.tick_once(app_db, fake, now=now + 12)
        row_sched = next((r for r in res_sched if r["conv_id"] == conv_sched), {})
        check("日程到点后后台 tick 把她搬过去",
              row_sched.get("scheduled_move") is True
              and row_sched.get("moved_to") == "大学教室"
              and app_db.get_current_location(conv_sched) == "大学教室",
              f"{row_sched} / {app_db.get_current_location(conv_sched)}")

        # ── 5) 客户端 /api/idle 轮询会记下活动 → 后台让位
        runtime.reset_for_tests()
        runtime.remember_key(user, "test-key")
        calls["act"].clear()
        conv_idle = make_conv(user, place="公寓客厅", last_seen=time.time())
        app_db.set_last_user_at(conv_idle, time.time())
        c = app.test_client()
        c.set_cookie("auth_token", generate_token(user))
        before = runtime.last_client_at(conv_idle)
        c.post(f"/api/idle/{conv_idle}")
        after = runtime.last_client_at(conv_idle)
        check("/api/idle 会记录客户端活动", after >= before and after > 0,
              f"{before} -> {after}")
        res_idle = server_tick.tick_once(app_db, fake, now=after + 1)
        check("刚 /api/idle 过的会话后台让位",
              conv_idle not in [r["conv_id"] for r in res_idle], str(res_idle))

        # ── 6) TESTING 下 start() 不起线程
        t = server_tick.start(app, app_db, fake, interval=0.1)
        check("TESTING 下不启动后台线程", t is None and not server_tick.is_running())
    finally:
        server_tick.offline.settle = real_settle
        server_tick.autonomy.maybe_act = real_maybe
        server_tick._has_server_key = real_has_key
        runtime.reset_for_tests()

    print()
    if FAILED:
        print("失败 %d 项:" % len(FAILED))
        for f in FAILED:
            print(" -", f)
        sys.exit(1)
    print("全部通过")


if __name__ == "__main__":
    main()
