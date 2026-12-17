# -*- coding: utf-8 -*-
"""v10.0「她的一天真的发生」探针（桩模型，零额度）

覆盖：
1. 日程里的日计划小事：解析、过滤睡眠时段、封顶、落库
2. 到点兑现：真实时间戳事件、道具/状态/完成/新约定后果、幂等
3. 她的日子进入自身：self 事件进入主提示（与「世界发生的事」区分）
4. 日终小结：life_notes.kind='day'、昨天/前天标签、注入【我们之间】与界面 payload、失败兜底
5. 缺席补写：有记录的日子写小结、完全没记录的日子一次补写、事件按真实日子挂时间
6. 离线睡眠修复：她此刻在睡仍记录事件但不发消息；提示词包含已记录的事
7. 生活值守：玩家离开超过 45 分钟但仍在值守窗口内，日计划照常兑现，且不触发自主行动/离线结算；客户端在时让位
8. 合并与继承：日子按真实日期合并（当前优先）、日计划事项随起点平移；继承保留后果/强度/日子/待兑现事项
9. 配置模板同步、网页/安卓「最近的日子」展示词
"""
import json
import os
import sys
import time
import uuid
from datetime import date, datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8")

import core.database as database  # noqa: E402

tmp = os.path.join(ROOT, ".testtmp", "day_" + uuid.uuid4().hex[:6])
os.makedirs(tmp, exist_ok=True)
database.DB_PATH = os.path.join(tmp, "chat.db")

from app import app, db as app_db            # noqa: E402
from core.auth import generate_token         # noqa: E402
import core.clock as clock                   # noqa: E402
import core.locations as locations           # noqa: E402
import core.runtime as runtime               # noqa: E402
import routes.chat_routes as chat_mod        # noqa: E402
import services.life as life                 # noqa: E402
import services.life_engine as life_engine   # noqa: E402
import services.life_merge as life_merge     # noqa: E402
import services.offline as offline           # noqa: E402
import services.schedule as schedule         # noqa: E402
import services.server_tick as server_tick   # noqa: E402
import services.world_context as world_context  # noqa: E402
from config import (                         # noqa: E402
    SCHEDULE_PROMPT, SCHEDULE_MAX_TOKENS, OFFLINE_PROMPT, LIFE_DAY_PROMPT,
    LIFE_BACKFILL_PROMPT, LIFE_ITEMS_MAX, LIFE_DAYS_SHOW,
)

FAILED = []


def check(name, cond, extra=""):
    print(("PASS  " if cond else "FAIL  ") + name + (f"  [{extra}]" if extra and not cond else ""))
    if not cond:
        FAILED.append(name)


# ── 夹具 ──────────────────────────────────────────────────
YUXIA_DAY = [
    {"start": 0, "end": 420, "activity": "睡着", "location": "尤夏的房间",
     "reply": "asleep", "enterable": False, "tag": "sleep"},
    {"start": 420, "end": 720, "activity": "在上课", "location": "大学教室",
     "reply": "busy", "enterable": False, "tag": "class"},
    {"start": 720, "end": 780, "activity": "在食堂吃午饭", "location": "食堂",
     "reply": "free", "enterable": True, "tag": "meal"},
    {"start": 780, "end": 1380, "activity": "没课，在公寓", "location": "公寓客厅",
     "reply": "free", "enterable": True, "tag": "free"},
    {"start": 1380, "end": 1440, "activity": "准备睡觉", "location": "尤夏的房间",
     "reply": "free", "enterable": True, "tag": "free"},
]
QINGMEI_DAY = [
    {"start": 0, "end": 450, "activity": "睡觉", "location": "青梅的房间",
     "reply": "asleep", "enterable": False, "tag": "sleep"},
    {"start": 450, "end": 1440, "activity": "在公寓", "location": "公寓客厅",
     "reply": "free", "enterable": True, "tag": "free"},
]
DAY_SCHEDULE = {"yuxia": YUXIA_DAY, "qingmei": QINGMEI_DAY}
DAY_ITEMS_RAW = [
    {"at": 100, "title": "梦游取快递", "description": "睡觉时不该发生。",
     "location": "便利店", "effect": {}},
    {"at": "16:00", "title": "取快递", "description": "去快递点取了箱子，排队排了一会儿。",
     "location": "便利店",
     "effect": {"道具": {"名字": "快递箱", "在哪": "公寓客厅",
                        "状态": "门口，还没拆", "后果": "要找时间拆开"},
                "状态": "饥饿", "完成": "周末去超市买洗衣液",
                "新约定": "明天把箱子里的东西整理好"}},
    {"at": 1380, "title": "整理书桌", "description": "把桌上的书和充电线收好。",
     "location": "公寓客厅", "effect": {}},
    {"at": 1200, "title": "第三件事", "description": "超过两件应被丢弃。",
     "location": "公寓客厅", "effect": {}},
]
DAY_WITH_ITEMS = dict(DAY_SCHEDULE, items=DAY_ITEMS_RAW)


def sched_json():
    payload = dict(DAY_SCHEDULE)
    payload["items"] = DAY_ITEMS_RAW
    return json.dumps(payload, ensure_ascii=False)


class DayLLM:
    """按提示词类型返回固定 JSON；记录调用与当前主对话提示词。"""

    def __init__(self, summary="上午上课，下午取了快递；晚上和青梅一起拆了箱子。"):
        self.calls = []
        self.summary = summary
        self.stream_prompt = ""
        self.stream_user = ""
        self.backfill_days = None

    def chat_sync(self, messages, system_prompt="", **kw):
        sp = system_prompt or ""
        user = messages[-1]["content"] if messages else ""
        self.calls.append({"system": sp, "user": user, "kw": kw})
        if "作息表" in sp:
            return sched_json()
        if "记下她刚过完的一天" in sp:
            return json.dumps({"summary": self.summary}, ensure_ascii=False)
        if "补记尤夏" in sp:
            days = self.backfill_days
            if days is None:
                days = [
                    {"day": 3, "summary": "去快递点取了件，下午在图书馆写作业，晚上回公寓。",
                     "events": [{"time": "16:20", "title": "去快递点取件",
                                 "description": "排了一会儿队，把箱子拿回公寓。"}]},
                ]
            return json.dumps({"days": days}, ensure_ascii=False)
        return "{}"

    def chat_stream(self, messages, system_prompt="", **kw):
        self.stream_prompt = system_prompt or ""
        self.stream_user = messages[-1]["content"] if messages else ""
        yield '{"对白": "嗯。"}'


def new_conv(user, start=None, story=None, place="公寓客厅"):
    conv = app_db.create_conversation(user)
    locations.ensure_defaults(app_db, conv)
    locations.switch_both(app_db, conv, place)
    if start:
        app_db.set_life_start_date(conv, start.isoformat())
    if story is not None:
        app_db.set_story_minutes(conv, story)
    return conv


def cache_day(conv, day, payload=None):
    app_db.set_day_schedule(conv, day, json.dumps(payload or DAY_SCHEDULE, ensure_ascii=False))


def main():
    app.config["TESTING"] = True
    user = app_db.get_user("awaxhei")["id"]
    c = app.test_client()
    c.set_cookie("auth_token", generate_token(user))
    runtime.reset_for_tests()
    real_chat_llm = chat_mod.deepseek
    real_has_key = server_tick._has_server_key

    # ── 1) 日计划事项解析与落库 ─────────────────────────────
    llm = DayLLM()
    conv = new_conv(user, story=1000)
    check("日程提示词要求排今天会发生的具体小事",
          "items" in SCHEDULE_PROMPT and "今天会发生的具体小事" in SCHEDULE_PROMPT
          and SCHEDULE_MAX_TOKENS >= 2400, str(SCHEDULE_MAX_TOKENS))
    data = schedule._generate(app_db, conv, 0, llm)
    check("能排出日程与日计划事项", bool(data) and "items" in data, str(data)[:80])
    items_all = app_db.get_day_items(conv, day=0)
    check("日计划事项落库（过滤睡眠时段、封顶两件）",
          len(items_all) == 2 and [i["title"] for i in items_all] == ["取快递", "整理书桌"],
          str([(i["title"], i["at_minutes"]) for i in items_all]))
    check("at 支持 16:00 并换算成当天分钟",
          items_all and items_all[0]["at_minutes"] == 16 * 60,
          str(items_all[0]["at_minutes"]) if items_all else "")
    check("事项带上地点与后果 JSON",
          items_all and items_all[0]["location"] == "便利店"
          and "快递箱" in (items_all[0].get("effect") or ""),
          str(items_all[0]) if items_all else "")
    check("睡眠时段的梦游事项被丢弃",
          all("梦游" not in i["title"] for i in items_all))

    # ── 2) 到点兑现与后果 ───────────────────────────────────
    app_db.add_life_note(conv, "thread", "周末去超市买洗衣液", importance=7)
    check("尚未来到的 23:00 事项不会提前发生",
          life_engine.actualize(app_db, conv, 1000) and
          any(i["title"] == "整理书桌" and i["status"] == "planned"
              for i in app_db.get_day_items(conv, day=0)))
    events_now = app_db.get_life_events(conv, limit=20)
    pick = [e for e in events_now if e["title"] == "取快递"]
    check("到点事项兑现成一条事件", len(pick) == 1, str(events_now))
    pick = pick[0] if pick else {}
    check("事件时间按事项时刻（不是兑现时刻）",
          pick.get("story_time") == clock.format_time(960), str(pick.get("story_time")))
    check("事件属于她自己（tier=self / misc / completed）",
          pick.get("tier") == "self" and pick.get("event_type") == "misc"
          and pick.get("status") == "completed", str(pick))
    done_item = next((i for i in app_db.get_day_items(conv, day=0) if i["title"] == "取快递"), {})
    check("已兑现事项标记 done 并记下事件 id",
          done_item.get("status") == "done" and int(done_item.get("event_id") or 0) > 0,
          str(done_item))
    prop = next((p for p in app_db.get_props(conv, "公寓客厅") if p["name"] == "快递箱"), {})
    check("事项后果：东西真的出现并留下待处理后果",
          prop.get("state") == "门口，还没拆" and prop.get("consequence") == "要找时间拆开",
          str(prop))
    check("事项后果：状态只在刚发生时生效", app_db.get_yuxia_state(conv) == "饥饿",
          app_db.get_yuxia_state(conv))
    threads = {n["text"]: n["status"] for n in app_db.get_life_notes(conv, kind="thread")}
    check("事项后果：做完的事被关掉、新留下的约定进 thread",
          threads.get("周末去超市买洗衣液") == "done"
          and threads.get("明天把箱子里的东西整理好") == "open", str(threads))
    before_events = len(app_db.get_life_events(conv, limit=50))
    check("同一事项不会重复兑现", life_engine.actualize(app_db, conv, 1000) == []
          and len(app_db.get_life_events(conv, limit=50)) == before_events)
    later = life_engine.actualize(app_db, conv, 1400)
    check("时间到了后面的事项才兑现",
          len(later) == 1 and later[0]["title"] == "整理书桌"
          and later[0]["story_time"] == clock.format_time(1380), str(later))
    check("文件/事件里已包含后一件事",
          any(e["title"] == "整理书桌" for e in app_db.get_life_events(conv, limit=20)))

    # ── 3) 她的日子进入自身提示 ─────────────────────────────
    app_db.set_story_minutes(conv, 1400)
    app_db.touch_last_seen(conv, time.time())
    self_block = world_context.recent_self_events_block(app_db, conv, 1400)
    check("主提示能看到她自己最近做的事",
          "【你最近自己做过的事】" in self_block and "取快递" in self_block,
          self_block[:200])
    check("世界事件流仍不把她自己的事当成世界事件",
          "取快递" not in world_context.recent_events_block(app_db, conv, 1400))
    chat_llm = DayLLM()
    chat_mod.deepseek = chat_llm
    try:
        resp = c.post("/api/chat", json={"conversation_id": conv, "message": "在吗"})
        raw_sse = resp.get_data(as_text=True)
    finally:
        chat_mod.deepseek = real_chat_llm
    check("对话主提示注入她自己的日子",
          "【你最近自己做过的事】" in chat_llm.stream_prompt
          and "取快递" in chat_llm.stream_prompt,
          chat_llm.stream_prompt[:200])
    check("对话正常返回", '"type": "done"' in raw_sse or "对白" in raw_sse or "嗯" in raw_sse,
          raw_sse[:160])

    # ── 4) 日终小结与「最近的日子」 ─────────────────────────
    llm2 = DayLLM(summary="上午上课，下午取了快递；晚上和青梅一起拆了箱子。")
    conv2 = new_conv(user, story=1000)
    cache_day(conv2, 0)
    life_engine.actualize(app_db, conv2, 1000)
    app_db.add_message(conv2, "user", "我回来了", channel="chat", story_minutes=900)
    app_db.add_message(conv2, "assistant", json.dumps({"对白": "嗯。"}, ensure_ascii=False),
                       channel="chat", story_minutes=901)
    day1_now = 1440 + 8 * 60
    stats = life_engine.close_days(app_db, conv2, day1_now, deepseek=llm2, allow_llm=True)
    notes2 = app_db.get_day_notes(conv2)
    check("过完的一天写成一条日子记忆",
          stats.get("days") == 1 and len(notes2) == 1
          and notes2[0]["kind"] == "day" and notes2[0]["story_minutes"] == 0
          and "取了快递" in notes2[0]["text"], f"{stats} / {notes2}")
    check("日终小结调用了一次模型", stats.get("calls") == 1, str(stats))
    days_in = life.days_payload(app_db, conv2, now_minutes=day1_now)
    check("日子带「昨天」与真实日期标签",
          days_in and days_in[0].startswith("昨天（") and "取了快递" in days_in[0],
          str(days_in))
    block2 = life.life_block(app_db, conv2)
    check("【我们之间】带上最近的日子",
          "【最近的日子】" in block2 and "取了快递" in block2, block2[-200:])
    payload2 = life.notes_payload(app_db, conv2)
    check("界面 payload 带上 days", bool(payload2.get("days"))
          and "取了快递" in payload2["days"][0], str(payload2.get("days")))
    calls_before = len(llm2.calls)
    again = life_engine.close_days(app_db, conv2, day1_now, deepseek=llm2, allow_llm=True)
    check("已收尾的日子不重复调模型", again.get("days") == 0 and len(llm2.calls) == calls_before,
          f"{again} / {len(llm2.calls) - calls_before}")

    # 失败兜底：模型无效输出时用日程与事件拼一句老实话
    conv3 = new_conv(user, story=1000)
    cache_day(conv3, 0)
    life_engine.actualize(app_db, conv3, 1000)
    bad = DayLLM()
    bad.chat_sync = lambda messages, system_prompt="", **kw: "{}"
    stats_bad = life_engine.close_days(app_db, conv3, day1_now, deepseek=bad, allow_llm=True)
    notes3 = app_db.get_day_notes(conv3)
    check("模型失败时日子仍有兜底小结",
          stats_bad.get("days") == 1 and bool(notes3)
          and ("上课" in notes3[0]["text"] or "取快递" in notes3[0]["text"]),
          str(notes3))

    # ── 5) 缺席补写：有记录写小结，没记录一次补写 ──────────────
    today = date.today()
    start4 = today - timedelta(days=4)
    llm4 = DayLLM()
    llm4.backfill_days = [
        {"day": 3, "summary": "去快递点取了件，下午在图书馆写作业，晚上回公寓。",
         "events": [{"time": "16:20", "title": "去快递点取件",
                     "description": "排了一会儿队，把箱子拿回公寓。"}]},
    ]
    conv4 = new_conv(user, start=start4, story=4 * 1440 + 600)
    cache_day(conv4, 2)  # 第 3 天有日程记录（会被写出日终小结）
    app_db.add_message(conv4, "user", "晚安", channel="chat", story_minutes=2 * 1440 + 23 * 60)
    seen_at = datetime.combine(today - timedelta(days=2), datetime.min.time()).replace(hour=20)
    app_db.touch_last_seen(conv4, seen_at.timestamp())
    stats4 = life_engine.close_days(app_db, conv4, 4 * 1440 + 10 * 60,
                                    deepseek=llm4, allow_llm=True)
    notes4 = {int(n["story_minutes"]) // 1440: n["text"]
              for n in app_db.get_day_notes(conv4)}
    check("有记录的日子写日终小结、没有记录的日子一次补写",
          stats4.get("days") == 2 and stats4.get("backfilled") == 1
          and 2 in notes4 and 3 in notes4, f"{stats4} / {notes4}")
    check("没有记录、且早于玩家离开那天的日子不凭空补写",
          1 not in notes4, str(notes4.keys()))
    check("补写调用一次模型、有记录的小结也调用一次",
          stats4.get("calls") == 2, str(stats4))
    ev4 = [e for e in app_db.get_life_events(conv4, limit=50) if "去快递点取件" in e["title"]]
    check("补写的小事按真实日子挂时间",
          bool(ev4) and ev4[0]["story_time"] == clock.format_time(3 * 1440 + 16 * 60 + 20)
          and ev4[0]["tier"] == "self", str(ev4))
    check("补写内容进了日子记忆",
          "图书馆" in notes4.get(3, ""), str(notes4))
    calls4 = len(llm4.calls)
    again4 = life_engine.close_days(app_db, conv4, 4 * 1440 + 10 * 60,
                                    deepseek=llm4, allow_llm=True)
    check("补写不重复", again4.get("days") == 0 and len(llm4.calls) == calls4,
          f"{again4} / {len(llm4.calls) - calls4}")

    # 无模型时也能补写（老实话兜底）
    conv5 = new_conv(user, start=start4, story=4 * 1440 + 600)
    app_db.touch_last_seen(conv5, seen_at.timestamp())
    stats5 = life_engine.close_days(app_db, conv5, 4 * 1440 + 10 * 60,
                                    deepseek=None, allow_llm=False)
    check("无模型时缺席日子也能收尾",
          stats5.get("backfilled") == 2 and stats5.get("calls") == 0
          and len(app_db.get_day_notes(conv5)) == 2, str(stats5))

    # ── 6) 离线睡眠修复 ────────────────────────────────────
    day0 = {"yuxia": [
        {"start": 0, "end": 450, "activity": "睡着", "location": "尤夏的房间",
         "reply": "asleep", "enterable": False, "tag": "sleep"},
        {"start": 450, "end": 720, "activity": "在上课", "location": "大学教室",
         "reply": "busy", "enterable": False, "tag": "class"},
        {"start": 720, "end": 780, "activity": "在食堂吃午饭", "location": "食堂",
         "reply": "free", "enterable": True, "tag": "meal"},
        {"start": 780, "end": 1260, "activity": "没课，在公寓", "location": "公寓客厅",
         "reply": "free", "enterable": True, "tag": "free"},
        {"start": 1260, "end": 1380, "activity": "在公寓看书", "location": "公寓客厅",
         "reply": "free", "enterable": True, "tag": "free"},
        {"start": 1380, "end": 1440, "activity": "准备睡觉", "location": "尤夏的房间",
         "reply": "free", "enterable": True, "tag": "free"},
    ], "qingmei": QINGMEI_DAY}
    day1 = {"yuxia": [
        {"start": 0, "end": 450, "activity": "睡着", "location": "尤夏的房间",
         "reply": "asleep", "enterable": False, "tag": "sleep"},
        {"start": 450, "end": 720, "activity": "在上课", "location": "大学教室",
         "reply": "busy", "enterable": False, "tag": "class"},
        {"start": 720, "end": 780, "activity": "在食堂吃午饭", "location": "食堂",
         "reply": "free", "enterable": True, "tag": "meal"},
        {"start": 780, "end": 1440, "activity": "没课，在公寓", "location": "公寓客厅",
         "reply": "free", "enterable": True, "tag": "free"},
    ], "qingmei": QINGMEI_DAY}
    conv6 = new_conv(user, story=1440 + 7 * 60)
    app_db.set_day_schedule(conv6, 0, json.dumps(day0, ensure_ascii=False))
    app_db.set_day_schedule(conv6, 1, json.dumps(day1, ensure_ascii=False))
    app_db.add_event(conv6, "misc", "已记录的小事", "晚上把衣服晾了。", "completed",
                     story_time="第1天 20:00", tier="self")
    app_db.touch_last_seen(conv6, time.time() - 10 * 3600)

    class SleepLLM:
        def __init__(self):
            self.prompt = ""
            self.calls = 0

        def chat_sync(self, messages, system_prompt="", **kw):
            self.calls += 1
            self.prompt = messages[-1]["content"] if messages else ""
            return json.dumps({
                "events": [{"title": "睡前看了会儿书", "description": "看到十一点才关灯。",
                            "minutes": 1320}],
                "messages": [{"text": "我先睡啦", "minutes": 1330}],
                "mood": "放松",
            }, ensure_ascii=False)

    sleep_llm = SleepLLM()
    written6 = offline.settle(app_db, conv6, sleep_llm, 1440 + 7 * 60)
    ev6 = [e for e in app_db.get_life_events(conv6, limit=20) if e["title"] == "睡前看了会儿书"]
    msgs6 = app_db.get_messages(conv6, channel="phone")
    check("睡着时回来仍记录这段时间的事", bool(ev6) and written6 == 0,
          f"written={written6} events={ev6}")
    check("事件按离开期间的真实时刻记录",
          bool(ev6) and ev6[0]["story_time"] == clock.format_time(1320),
          str(ev6[0]["story_time"]) if ev6 else "")
    check("睡着时提醒模型不发消息", "她此刻在睡" in sleep_llm.prompt,
          sleep_llm.prompt[-200:])
    check("提示词带上已经记下的事，避免重复",
          "最近已经记下的事" in sleep_llm.prompt and "已记录的小事" in sleep_llm.prompt,
          sleep_llm.prompt[-240:])
    check("睡着时一条消息都不落库", len(msgs6) == 0, str([m["content"] for m in msgs6]))
    check("离线提示词与旧测试关键句保持兼容",
          "不在的时候" in OFFLINE_PROMPT and "还没被记下" in OFFLINE_PROMPT)

    # ── 7) 生活值守 tick ───────────────────────────────────
    conv7 = new_conv(user, story=1000)
    cache_day(conv7, 0, DAY_WITH_ITEMS)
    app_db.touch_last_seen(conv7, time.time() - 2 * 3600)  # 离开 2 小时：超出 45 分钟活跃窗口
    now_ts = time.time()

    # 旧会话/暂停会话不进入值守候选
    conv_old = new_conv(user, story=1000)
    app_db.touch_last_seen(conv_old, now_ts - 200 * 3600)
    conv_paused = new_conv(user, story=1000)
    app_db.set_paused(conv_paused, True)
    app_db.touch_last_seen(conv_paused, now_ts - 2 * 3600)
    watch_ids = {r["id"] for r in app_db.get_life_watch_candidates(now_ts - 168 * 3600, limit=50)}
    check("生活值守只取最近数天内的会话（旧会话/暂停的不动）",
          conv7 in watch_ids and conv_old not in watch_ids and conv_paused not in watch_ids,
          f"conv7={conv7 in watch_ids} old={conv_old in watch_ids} paused={conv_paused in watch_ids}")

    calls = {"settle": 0, "act": 0}
    real_settle = server_tick.offline.settle
    real_act = server_tick.autonomy.maybe_act
    real_active = app_db.get_tick_candidates
    real_watch = app_db.get_life_watch_candidates

    def fake_settle(*a, **k):
        calls["settle"] += 1

    def fake_act(*a, **k):
        calls["act"] += 1
        return None

    server_tick.offline.settle = fake_settle
    server_tick.autonomy.maybe_act = fake_act
    app_db.get_tick_candidates = lambda since, limit=5: []
    app_db.get_life_watch_candidates = lambda since, limit=2: [{
        "id": conv7, "user_id": user,
        "last_seen_at": now_ts - 2 * 3600, "last_user_at": 0}]
    server_tick._has_server_key = lambda d: False
    runtime.reset_for_tests()
    try:
        res7 = server_tick.tick_once(app_db, DayLLM(), now=now_ts)
        row7 = next((r for r in res7 if r["conv_id"] == conv7), {})
        check("离开 45 分钟后，生活值守仍推进她的日计划",
              bool(row7) and int((row7.get("life") or {}).get("items") or 0) >= 1
              and any(i["title"] == "取快递" and i["status"] == "done"
                      for i in app_db.get_day_items(conv7, day=0)),
              str(row7))
        check("值守时不触发自主行动/离线结算",
              calls["settle"] == 0 and calls["act"] == 0, str(calls))
        check("没有模型 Key 时规则部分照常兑现",
              any(e["title"] == "取快递" for e in app_db.get_life_events(conv7, limit=20)))
        # 客户端刚活动过：后台让位
        runtime.touch_client(conv7, now_ts)
        res_skip = server_tick.tick_once(app_db, DayLLM(), now=now_ts + 2)
        check("客户端仍在时值守让位", conv7 not in [r["conv_id"] for r in res_skip],
              str(res_skip))
    finally:
        server_tick.offline.settle = real_settle
        server_tick.autonomy.maybe_act = real_act
        app_db.get_tick_candidates = real_active
        app_db.get_life_watch_candidates = real_watch
        server_tick._has_server_key = real_has_key
        runtime.reset_for_tests()

    # ── 8) 合并与继承 ──────────────────────────────────────
    src = new_conv(user, story=1000)
    app_db.upsert_day_note(src, 0, "今天在公寓收拾了房间。")
    app_db.set_prop(src, "公寓客厅", "快递箱", "门口", consequence="要拆开")
    app_db.add_life_note(src, "tension", "昨晚那句话还没过去", intensity=2)
    app_db.replace_day_items(src, 0, [{"at": 960, "title": "取快递",
                                       "description": "去快递点。",
                                       "location": "便利店", "effect": {}}])
    dst = new_conv(user, story=1000)
    app_db.inherit_life(src, dst, now_minutes=1000)
    dst_notes = app_db.get_day_notes(dst)
    dst_prop = next((p for p in app_db.get_props(dst, "公寓客厅") if p["name"] == "快递箱"), {})
    dst_tension = app_db.get_life_notes(dst, kind="tension", status="open")
    dst_items = app_db.get_day_items(dst, day=0)
    check("继承生活：日子、物件后果、心结强度与待兑现事项都带走",
          len(dst_notes) == 1 and dst_prop.get("consequence") == "要拆开"
          and dst_tension and int(dst_tension[0].get("intensity") or 0) == 2
          and len(dst_items) == 1 and dst_items[0]["title"] == "取快递",
          f"{dst_notes} / {dst_prop} / {dst_tension} / {dst_items}")

    target = new_conv(user, start=today, story=1000)
    app_db.upsert_day_note(target, 0, "今天在公寓里过。")
    app_db.replace_day_items(target, 0, [{"at": 960, "title": "取快递",
                                          "description": "去快递点。",
                                          "location": "便利店", "effect": {}}])
    source = new_conv(user, start=today - timedelta(days=1), story=1000)
    app_db.upsert_day_note(source, 0, "昨天去上了课。")
    app_db.upsert_day_note(source, 1, "今天去图书馆了。")
    merged = life_merge.merge(app_db, target, [source], delete_sources=True, user_id=user)
    merged_days = {int(n["story_minutes"]) // 1440: n["text"]
                   for n in app_db.get_day_notes(target)}
    merged_items = app_db.get_day_items(target)
    check("合并后日子按真实日期合并（同一天当前生活优先）",
          merged.get("days") == 2 and merged_days.get(0) == "昨天去上了课。"
          and merged_days.get(1) == "今天在公寓里过。", f"{merged.get('days')} / {merged_days}")
    check("合并后待兑现事项随生活起点平移",
          any(i["title"] == "取快递" and i["day"] == 1 and i["at_minutes"] == 1440 + 960
              for i in merged_items), str(merged_items))

    # ── 9) 配置模板与界面 ──────────────────────────────────
    tpl = open(os.path.join(ROOT, "config_template.py"), encoding="utf-8").read()
    for token in ("LIFE_DAY_PROMPT", "LIFE_BACKFILL_PROMPT", "LIFE_WATCH_HOURS",
                  "LIFE_DAYS_SHOW", "今天会发生的具体小事"):
        check(f"配置模板同步：{token}", token in tpl)
    web = open(os.path.join(ROOT, "static", "js", "app.js"), encoding="utf-8").read()
    check("网页近况面板展示「最近的日子」", "最近的日子" in web and "notes.days" in web)
    kt_model = open(os.path.join(ROOT, "android", "app", "src", "main", "java",
                                 "com", "yuxia", "chat", "Model.kt"), encoding="utf-8").read()
    kt_sheet = open(os.path.join(ROOT, "android", "app", "src", "main", "java",
                                 "com", "yuxia", "chat", "EventSheet.kt"), encoding="utf-8").read()
    check("安卓解析并展示 days",
          "val days: List<String>" in kt_model and 'strings("days")' in kt_model
          and "最近的日子" in kt_sheet)

    print()
    if FAILED:
        print(f"失败 {len(FAILED)} 项:")
        for f in FAILED:
            print(" -", f)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
