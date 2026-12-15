"""v8.1 生活轨道探针（桩模型，零额度）

验证「日程真的推动她的位置」：
1. 星期按目标那一天算；生活起始日跨会话继承、老会话回填
2. 每个日程时段只对齐一次；不在一起→按安排走；在一起→留下陪青梅；手动带走/自己走开→本档不再拉回
3. 没有已生成日程时不搬人（兜底模板只作背景）
4. /api/scene、/api/idle、/api/chat 会按时段对齐；聊天中途跨时段会推 scene/autonomy
5. 没有后果的 medium/high 随机事件被降级为 low
"""
import datetime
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
import core.clock as clock                   # noqa: E402
import core.locations as locations           # noqa: E402
import routes.chat_routes as chat_mod        # noqa: E402
import services.event_engine as events       # noqa: E402
import services.life_tick as life_tick       # noqa: E402
import services.schedule as schedule         # noqa: E402
import services.time_keeper as time_keeper   # noqa: E402

FAILED = []


def check(name, cond, extra=""):
    print(("PASS  " if cond else "FAIL  ") + name + (f"  [{extra}]" if extra and not cond else ""))
    if not cond:
        FAILED.append(name)


def sse(body):
    out = []
    for line in body.split("\n"):
        if line.startswith("data: "):
            try:
                out.append(json.loads(line[6:]))
            except Exception:
                pass
    return out


DAY = {
    "yuxia": [
        {"start": 0, "end": 480, "activity": "睡着", "location": "尤夏的房间",
         "reply": "asleep", "enterable": False, "tag": "sleep"},
        {"start": 480, "end": 720, "activity": "在上课", "location": "大学教室",
         "reply": "busy", "enterable": False, "tag": "class"},
        {"start": 720, "end": 780, "activity": "在食堂吃午饭", "location": "食堂",
         "reply": "free", "enterable": True, "tag": "meal"},
        {"start": 780, "end": 1440, "activity": "没课，窝在公寓", "location": "公寓客厅",
         "reply": "free", "enterable": True, "tag": "free"},
    ],
    "qingmei": [],
}


def new_conv(user, yuxia="公寓客厅", player="厨房", story_minutes=540, schedule_day=0):
    conv = app_db.create_conversation(user)
    locations.ensure_defaults(app_db, conv)
    app_db.set_current_location(conv, yuxia)
    app_db.set_player_location(conv, player)
    app_db.set_story_minutes(conv, story_minutes)
    app_db.set_day_schedule(conv, schedule_day, json.dumps(DAY, ensure_ascii=False))
    app_db.add_message(conv, "user", "在吗", channel="chat", story_minutes=story_minutes)
    return conv


class StubLLM:
    def __init__(self, reply='{"对白": "在上课，晚点说。"}'):
        self.reply = reply
        self.system_prompt = ""
        self.user_msg = ""
        self.calls = 0

    def chat_stream(self, messages, system_prompt="", api_key_override=None, temperature=0.7):
        self.system_prompt = system_prompt
        self.user_msg = messages[-1]["content"] if messages else ""
        yield self.reply

    def chat_sync(self, messages, system_prompt="", **kw):
        self.calls += 1
        return "{}"


def main():
    app.config["TESTING"] = True
    user = app_db.get_user("awaxhei")["id"]
    c = app.test_client()
    c.set_cookie("auth_token", generate_token(user))
    real_llm = chat_mod.deepseek

    # ── 0) 生活起始日：新会话是今天；可回填/读取；老会话 v20 迁移有值
    conv0 = app_db.create_conversation(user)
    today = datetime.date.today().isoformat()
    check("新会话生活起始日是今天", app_db.get_life_start_date(conv0) == today,
          app_db.get_life_start_date(conv0))
    app_db.set_life_start_date(conv0, "2026-12-01")
    check("生活起始日可写可读", app_db.get_life_start_date(conv0) == "2026-12-01")
    app_db.set_story_minutes(conv0, 0)
    rm = time_keeper.real_minutes(conv0, app_db)
    expect_days = (datetime.date.today() - datetime.date(2026, 12, 1)).days
    check("第几天按生活起始日算（不是会话创建日）",
          rm // 1440 == expect_days, f"{rm // 1440} vs {expect_days}")

    # ── 1) 星期按目标那一天算（不是今天）
    class DateLLM:
        def __init__(self):
            self.last = ""

        def chat_sync(self, messages, **kw):
            self.last = messages[0]["content"]
            return json.dumps({"yuxia": DAY["yuxia"], "qingmei": []}, ensure_ascii=False)

    conv_d = app_db.create_conversation(user)
    locations.ensure_defaults(app_db, conv_d)
    app_db.set_life_start_date(conv_d, "2026-12-14")     # 周一
    dllm = DateLLM()
    schedule._generate(app_db, conv_d, 0, dllm)
    check("第 1 天按起始日的星期（2026-12-14 周一）",
          "2026-12-14" in dllm.last and "周一" in dllm.last, dllm.last[:80])
    schedule._generate(app_db, conv_d, 5, dllm)
    check("第 6 天按目标日的星期（2026-12-19 周六）",
          "2026-12-19" in dllm.last and "周六" in dllm.last, dllm.last[:80])

    # ── 1b) 真实日期与「今天接下来」：界面不再只显示「第N天」
    check("真实日期格式（2026-12-15 是周二）",
          clock.format_wall_time(9 * 60 + 5, "2026-12-15") == "12月15日 周二 09:05",
          clock.format_wall_time(9 * 60 + 5, "2026-12-15"))
    decorated = clock.decorate_events(
        [{"title": "a", "story_time": "第一天 07:12"},
         {"title": "b", "story_time": "第二天 23:05"}], "2026-12-15")
    check("事件补上真实日期分组标签",
          decorated[0].get("day_label") == "12月15日 周二"
          and decorated[1].get("day_label") == "12月16日 周三",
          str([(e.get("day_label"), e.get("wall_time")) for e in decorated]))
    check("没有起始日时安全退回空标签",
          clock.decorate_events([{"story_time": "第一天 07:12"}], "")[0].get("day_label") is None)

    conv_plan = new_conv(user)
    plan_txt = schedule.day_plan(app_db, conv_plan, 540, "yuxia", limit=2)
    check("今天接下来只列后面的安排（不重复当前这一档）",
          "食堂" in plan_txt and "在上课" not in plan_txt and "窝在公寓" in plan_txt,
          plan_txt)

    # ── 2) 没有缓存日程时不搬人（兜底只当提示词背景）
    conv_none = app_db.create_conversation(user)
    locations.ensure_defaults(app_db, conv_none)
    app_db.set_current_location(conv_none, "公寓客厅")
    app_db.set_player_location(conv_none, "厨房")
    app_db.set_story_minutes(conv_none, 540)
    check("没有已生成日程时 cached_block_at 为空",
          schedule.cached_block_at(app_db, conv_none, 540) is None)
    check("没有已生成日程时不按兜底搬人",
          life_tick.sync_yuxia_location(app_db, conv_none, 540) is None
          and app_db.get_current_location(conv_none) == "公寓客厅")

    # ── 3) 不在一起：到点她按安排去上课；同一档只搬一次
    conv1 = new_conv(user)
    events_before = app_db.get_recent_events(conv1, limit=20)
    res = life_tick.sync_yuxia_location(app_db, conv1, 540)
    check("不在一起时按时段搬去教室",
          bool(res) and res.get("moved") and res.get("to") == "大学教室", str(res))
    check("她的位置真的变了", app_db.get_current_location(conv1) == "大学教室",
          app_db.get_current_location(conv1))
    evs = app_db.get_recent_events(conv1, limit=20)
    check("搬动记进近况（她自己去的，tier=self）",
          any("尤夏去了大学教室" in (e.get("title") or "")
              and e.get("tier") == "self" for e in evs),
          str([(e.get("title"), e.get("tier")) for e in evs]))
    check("同一时段不重复搬", life_tick.sync_yuxia_location(app_db, conv1, 545) is None)
    # 玩家没动；下个时段（12:00 食堂）再跟
    res2 = life_tick.sync_yuxia_location(app_db, conv1, 12 * 60 + 5)
    check("下一个时段跟着日程去食堂",
          bool(res2) and res2.get("moved") and res2.get("to") == "食堂", str(res2))

    # ── 4) 在一起：她留下陪青梅；玩家离开后同一档也不被课表拉走
    conv2 = new_conv(user, yuxia="公寓客厅", player="公寓客厅")
    res = life_tick.sync_yuxia_location(app_db, conv2, 540)
    check("在一起时她留下（不搬）",
          bool(res) and res.get("moved") is False and res.get("reason") == "co_located",
          str(res))
    check("位置仍在公寓客厅", app_db.get_current_location(conv2) == "公寓客厅")
    app_db.set_player_location(conv2, "厨房")
    check("同一档玩家离开也不立刻按课表拽走",
          life_tick.sync_yuxia_location(app_db, conv2, 545) is None
          and app_db.get_current_location(conv2) == "公寓客厅")

    # ── 5) 手动带她走：本档不被日程拉回，下个时段才跟
    conv3 = new_conv(user)
    life_tick.mark_current_block(app_db, conv3, 540)
    app_db.set_current_location(conv3, "公寓玄关")
    check("手动移动后本档不再被日程覆盖",
          life_tick.sync_yuxia_location(app_db, conv3, 550) is None
          and app_db.get_current_location(conv3) == "公寓玄关")
    res3 = life_tick.sync_yuxia_location(app_db, conv3, 12 * 60 + 1)
    check("到了下一档才重新跟日程",
          bool(res3) and res3.get("moved") and res3.get("to") == "食堂", str(res3))

    # ── 6) /api/scene 打开时对齐（测试里显式打开 SCHEDULE_SYNC_FORCE）
    app.config["SCHEDULE_SYNC_FORCE"] = True
    stub = StubLLM()
    chat_mod.deepseek = stub
    try:
        conv_s = new_conv(user, yuxia="公寓客厅", player="厨房")
        scene = c.get(f"/api/scene/{conv_s}").get_json() or {}
        check("打开场景时按时段对齐",
              scene.get("location") == "大学教室", str(scene.get("location")))
        check("场景接口带生活起始日", bool(scene.get("life_start_date")),
              str(scene.get("life_start_date")))
        check("场景接口给出真实时间（12月15日 周二 09:00）",
              scene.get("wall_time") == clock.format_wall_time(540, today),
              str(scene.get("wall_time")))

        # ── 7) /api/idle 心跳：跨时段会报一次 move（前端会更新场景）
        conv_i = new_conv(user, yuxia="公寓客厅", player="厨房")
        app_db.set_last_user_at(conv_i, time.time())
        r = c.post(f"/api/idle/{conv_i}").get_json() or {}
        check("idle 心跳按时段搬人并报 move",
              r.get("acted") is True and r.get("action") == "move"
              and r.get("location") == "大学教室", str(r)[:220])
        check("idle 回传新场景", isinstance(r.get("scene"), dict)
              and r.get("scene", {}).get("location") == "大学教室", str(r.get("scene"))[:120])
        check("idle 搬动后真实位置已更新",
              app_db.get_current_location(conv_i) == "大学教室")
        r2 = c.post(f"/api/idle/{conv_i}").get_json() or {}
        check("同一档第二次心跳不重复搬", r2.get("acted") is False, str(r2)[:160])

        # ── 8) /api/chat：跨时段时先搬人，再回话；SSE 推 move + 提示词地点正确
        conv_c = new_conv(user, yuxia="公寓客厅", player="厨房")
        stub2 = StubLLM()
        chat_mod.deepseek = stub2
        r = c.post("/api/chat", json={"conversation_id": conv_c, "message": "你在哪"})
        evs = sse(r.data.decode("utf-8"))
        kinds = [e.get("type") for e in evs]
        check("聊天接口正常结束", "done" in kinds, str(kinds))
        check("聊天中途跨时段会推进一次 move",
              any(e.get("type") == "autonomy" and e.get("action") == "move"
                  and e.get("scheduled") for e in evs), str([e.get("type") for e in evs]))
        check("提示词里的她已在大学教室",
              "【你此刻在哪】大学教室" in stub2.system_prompt, stub2.system_prompt[:400])
        check("提示词里的青梅仍在厨房",
              "【青梅此刻在哪】厨房" in stub2.system_prompt, stub2.system_prompt[:400])
        check("提示词里有她今天接下来的安排",
              "【今天接下来】" in stub2.system_prompt and "食堂" in stub2.system_prompt,
              stub2.system_prompt[-600:])
        st_ev = next((e for e in evs if e.get("type") == "story_time"), {})
        check("聊天流里的时钟带真实时间",
              bool(st_ev.get("wall_time")) and st_ev.get("wall_time", "").endswith("09:00"),
              str(st_ev))
        check("她的位置确实变了", app_db.get_current_location(conv_c) == "大学教室")
    finally:
        chat_mod.deepseek = real_llm
        app.config.pop("SCHEDULE_SYNC_FORCE", None)

    # ── 9) 继承生活时起始日/时段 key 一起走；重新开始才是今天
    import hashlib
    app_db.sync_accounts({"tick_tester": hashlib.sha256(b"pw").hexdigest()})
    uid = app_db.get_user("tick_tester")["id"]
    c2 = app.test_client()
    c2.set_cookie("auth_token", generate_token(uid))
    src = new_conv(uid, yuxia="公寓客厅", player="厨房")
    app_db.set_life_start_date(src, "2026-12-01")
    app_db.set_schedule_sync_key(src, "keep-key")
    app_db.touch_conversation(src)
    info = c2.post("/api/history/new", json={}).get_json() or {}
    new_id = info.get("id", "")
    check("新会话继承生活起始日",
          new_id and app_db.get_life_start_date(new_id) == "2026-12-01",
          app_db.get_life_start_date(new_id) if new_id else "")
    check("新会话继承已处理的时段 key",
          new_id and app_db.get_schedule_sync_key(new_id) == "keep-key",
          app_db.get_schedule_sync_key(new_id) if new_id else "")

    # 从指定的旧会话继续：即使它不是最近一段，也从它继承「这一段生活」
    old = new_conv(uid, yuxia="公寓客厅", player="厨房")
    app_db.add_life_note(old, "fact", "旧日子的记忆", importance=7)
    app_db.touch_conversation(old)
    newer = new_conv(uid, yuxia="公寓客厅", player="厨房")
    app_db.add_life_note(newer, "fact", "新日子的记忆", importance=7)
    app_db.touch_conversation(newer)
    info3 = c2.post("/api/history/new", json={"from_conversation_id": old}).get_json() or {}
    from_old = info3.get("id", "")
    notes3 = [n["text"] for n in app_db.get_life_notes(from_old, "fact")] if from_old else []
    check("可以从指定的旧会话继续（不是最近的）",
          bool(from_old) and info3.get("continued_from") == old
          and "旧日子的记忆" in notes3 and "新日子的记忆" not in notes3,
          f"{info3} / {notes3}")

    info2 = c2.post("/api/history/new", json={"fresh": True}).get_json() or {}
    fresh_id = info2.get("id", "")
    check("重新开始生活从今天算起",
          fresh_id and app_db.get_life_start_date(fresh_id) == today,
          app_db.get_life_start_date(fresh_id) if fresh_id else "")

    # ── 9b) /api/events 与 /api/history：真实日期标签 + wall_time
    conv_date = new_conv(user)
    app_db.set_life_start_date(conv_date, "2026-12-15")
    app_db.add_event(conv_date, "random", "窗外下雨了", "雨点打在窗上", "active",
                     story_time="第一天 08:00", tier="low")
    ev_res = c.get(f"/api/events/{conv_date}").get_json() or {}
    ev0 = (ev_res.get("events") or [{}])[0]
    check("/api/events 事件带真实日期标签",
          ev0.get("day_label") == "12月15日 周二", str(ev0))
    check("/api/events 回传真实时间与起始日",
          ev_res.get("life_start_date") == "2026-12-15"
          and ev_res.get("wall_time") == clock.format_wall_time(540, "2026-12-15"),
          f"{ev_res.get('life_start_date')} / {ev_res.get('wall_time')}")
    hi_res = c.get(f"/api/history/{conv_date}").get_json() or {}
    check("/api/history 同样带真实日期与起始日",
          (hi_res.get("events") or [{}])[0].get("day_label") == "12月15日 周二"
          and hi_res.get("life_start_date") == "2026-12-15"
          and bool(hi_res.get("wall_time")),
          str({k: hi_res.get(k) for k in ("life_start_date", "wall_time")}))

    # ── 10) 没有后果的 medium/high 随机事件被降级成 low
    conv_r = new_conv(user, yuxia="便利店", player="便利店")
    for i in range(4):
        app_db.add_message(conv_r, "user", f"第{i}句", channel="chat")
    plain_event = {
        "random_event": {
            "type": "random", "title": "窗外有猫叫", "description": "一只猫在窗外叫了一声。",
            "location": "便利店", "intensity": "high", "context_reason": "安静",
        }
    }

    class EventStub:
        def chat_sync(self, messages, **kw):
            return json.dumps(plain_event, ensure_ascii=False)

    real_pick = events.pick_tier
    events.pick_tier = lambda: "high"
    try:
        got = events._run_random_event(conv_r, app_db, EventStub(), now_minutes=600)
    finally:
        events.pick_tier = real_pick
    check("无后果 high 事件被降级为 low",
          bool(got) and got.get("intensity") == "low" and got.get("intensity_requested") == "high",
          str(got))
    rows = [e for e in app_db.get_recent_events(conv_r, limit=10) if e.get("event_type") == "random"]
    check("落库的 tier 也是 low", bool(rows) and rows[-1].get("tier") == "low",
          str(rows[-1].get("tier") if rows else None))

    # 有后果的 high 事件保留 high
    change_event = {
        "random_event": {
            "type": "random", "title": "便利店关东煮翻了", "description": "锅歪了，汤洒了一地。",
            "location": "便利店", "intensity": "high", "context_reason": "刚买的关东煮",
            "objects": [{"名字": "关东煮锅", "状态": "歪在台面上，汤洒了一地"}],
            "state": "忙碌",
        }
    }

    class ChangeStub:
        def chat_sync(self, messages, **kw):
            return json.dumps(change_event, ensure_ascii=False)

    conv_r2 = new_conv(user, yuxia="便利店", player="便利店")
    for i in range(4):
        app_db.add_message(conv_r2, "user", f"第{i}句", channel="chat")
    events.pick_tier = lambda: "high"
    try:
        got2 = events._run_random_event(conv_r2, app_db, ChangeStub(), now_minutes=600)
    finally:
        events.pick_tier = real_pick
    check("有后果的 high 事件保留 high",
          bool(got2) and got2.get("intensity") == "high", str(got2))
    check("事件真的改了状态/物件",
          app_db.get_yuxia_state(conv_r2) == "忙碌"
          and any(p["name"] == "关东煮锅" for p in app_db.get_props(conv_r2, "便利店")),
          f"{app_db.get_yuxia_state(conv_r2)} / {app_db.get_props(conv_r2, '便利店')}")

    print()
    if FAILED:
        print(f"失败 {len(FAILED)} 项:")
        for name in FAILED:
            print(" -", name)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
