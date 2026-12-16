"""v19「回到生活」真实性探针（桩模型，零额度）

覆盖这次方向修正的核心承诺：
1. 生活继续：新会话继承家、东西、人、生活记忆、近况、时钟与接触；fresh 才重新开始
2. 生活记忆：从对话提炼 fact / thread / moment（可关闭），注入主对话；逐句流水不再进主提示
3. 内容机器停机：不自动写「故事进展」、不生成旁白、不自动搬人；近况只留真实发生过的事
4. 节奏：她不再 20 秒追一条；空会话不主动；none 会退避；最多连发两条
5. presence：打开历史/场景不清零「离开多久」；离线先结算再推进；消息带真实故事时间
6. 旧数据清理：叫「尤夏/可爱尤夏」的 NPC 不是第三人；旧的心理点评不进主提示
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

tmp = os.path.join(ROOT, ".testtmp", "realism_" + uuid.uuid4().hex[:6])
os.makedirs(tmp, exist_ok=True)
database.DB_PATH = os.path.join(tmp, "chat.db")

from app import app, db as app_db            # noqa: E402
from core.auth import generate_token         # noqa: E402
import core.clock as clock                   # noqa: E402
import core.locations as locations           # noqa: E402
import routes.chat_routes as chat_mod        # noqa: E402
import services.autonomy as autonomy         # noqa: E402
import services.event_engine as events       # noqa: E402
import services.life as life                 # noqa: E402
import services.intimacy as intimacy         # noqa: E402
import services.npc as npc                   # noqa: E402
import services.world_context as world_context  # noqa: E402
from config import (                         # noqa: E402
    AUTONOMY_MAX_CONSECUTIVE, AUTONOMY_WAIT_FIRST_SECONDS,
    AUTONOMY_NONE_WAIT_FIRST_SECONDS, AUTONOMY_STREAK_WINDOW_SECONDS,
    IDLE_POLL_SECONDS, CHARACTER_DESC_ENABLED, SCENE_WATCHER_ENABLED,
    CONTEXT_WRITER_ENABLED, EVENT_AUTO_SUMMARY_ENABLED,
    RANDOM_EVENT_BASE_PROB, RANDOM_EVENT_COOLDOWN_MINUTES,
    LIFE_NOTES_MAX_FACTS, LIFE_NOTES_MAX_SELF, LIFE_NOTES_MAX_TENSIONS,
)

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


class StubLLM:
    """按提示词区分的桩：主对话 / 生活记忆 / 其他小调用"""

    def __init__(self, reply='{"对白": "嗯。"}', life_payload=None):
        self.reply = reply
        self.life_payload = life_payload
        self.stream_prompt = ""
        self.calls = 0
        self.sync_prompts = []

    def chat_stream(self, messages, system_prompt="", api_key_override=None, temperature=0.7):
        self.stream_prompt = system_prompt
        yield self.reply

    def chat_sync(self, messages, system_prompt="", **kw):
        self.calls += 1
        sp = system_prompt or ""
        self.sync_prompts.append(sp)
        if "你们之间" in sp and self.life_payload is not None:
            return json.dumps(self.life_payload, ensure_ascii=False)
        return "{}"


def new_conv(user, place="公寓客厅", both=True, with_user=True):
    conv = app_db.create_conversation(user)
    locations.ensure_defaults(app_db, conv)
    if both:
        locations.switch_both(app_db, conv, place)
    if with_user:
        app_db.add_message(conv, "user", "在吗", channel="chat")
    return conv


def make_user(c, name, password="pw"):
    import hashlib
    app_db.sync_accounts({name: hashlib.sha256(password.encode()).hexdigest()})
    uid = app_db.get_user(name)["id"]
    c.set_cookie("auth_token", generate_token(uid))
    return uid


def main():
    app.config["TESTING"] = True
    user = app_db.get_user("awaxhei")["id"]
    c = app.test_client()
    c.set_cookie("auth_token", generate_token(user))
    real_llm = chat_mod.deepseek

    # ── 0) 方向开关：内容机器默认停机
    check("自动「故事进展」默认关闭", EVENT_AUTO_SUMMARY_ENABLED is False)
    check("每轮旁白默认关闭", CHARACTER_DESC_ENABLED is False)
    check("场景观察者默认关闭", SCENE_WATCHER_ENABLED is False)
    check("情境撰写默认关闭", CONTEXT_WRITER_ENABLED is False)
    check("随机事件明显降频（基础概率 < 5%）", RANDOM_EVENT_BASE_PROB < 0.05,
          str(RANDOM_EVENT_BASE_PROB))
    check("随机事件冷却拉长到 90 分钟", RANDOM_EVENT_COOLDOWN_MINUTES == 90,
          str(RANDOM_EVENT_COOLDOWN_MINUTES))
    check("no major：随机事件不再制造剧情级转折",
          all(w == 0 for n, w in events.RANDOM_EVENT_TIERS if n == "major"))

    # ── 1) 生活记忆：提炼 / 去重 / 关闭 thread / 注入主对话
    conv = new_conv(user, with_user=False)
    for role, text in [
        ("user", "我下周三下午三点在科技园面试，有点紧张"),
        ("assistant", "三点。尤夏记着了。"),
        ("user", "周末记得提醒我买洗衣液"),
        ("assistant", "嗯。"),
        ("user", "对了，我不吃香菜"),
    ]:
        app_db.add_message(conv, role, text, channel="chat")
    payload = {
        "facts": ["青梅下周三下午三点在科技园面试", "青梅不吃香菜"],
        "self": ["尤夏下周一要交数据库作业"],
        "threads": ["周末买洗衣液"],
        "done": [],
        "tensions": ["昨晚青梅忘了约定，她还有点在意"],
        "resolved": [],
        "moments": ["面试前她有点紧张"],
    }
    llm = StubLLM(life_payload=payload)
    added = life.extract(app_db, conv, llm, 600, force=True)
    check("生活记忆能提炼出事实", added and len(added["facts"]) == 2, str(added))
    check("事实落库", app_db.count_life_notes(conv, "fact") == 2)
    check("约定落库且是 open", app_db.count_life_notes(conv, "thread", "open") == 1)
    check("片段落库", app_db.count_life_notes(conv, "moment") == 1)
    check("她自己的事落库", added and added.get("self") == ["尤夏下周一要交数据库作业"]
          and app_db.count_life_notes(conv, "self") == 1, str(added))
    check("没过去的事落库且 open",
          added and added.get("tensions") == ["昨晚青梅忘了约定，她还有点在意"]
          and app_db.count_life_notes(conv, "tension", "open") == 1, str(added))

    # 同样的内容再来一次：不重复记
    added2 = life.extract(app_db, conv, llm, 610, force=True)
    check("重复的事实/约定/片段/self/tension 不再记", added2 is None,
          str(added2))
    check("事实数量没涨", app_db.count_life_notes(conv, "fact") == 2)

    # 约定完成、情绪说开 + 新增事实
    llm2 = StubLLM(life_payload={
        "facts": ["青梅下周三下午三点在科技园面试"],   # 旧事实，不重复
        "self": [],
        "threads": [],
        "done": ["周末买洗衣液"],
        "tensions": [],
        "resolved": ["昨晚青梅忘了约定，她还有点在意"],
        "moments": [],
    })
    added3 = life.extract(app_db, conv, llm2, 700, force=True)
    check("done 把约定关掉", added3 and added3["done"] == ["周末买洗衣液"], str(added3))
    check("resolved 把没过去的事关掉",
          added3 and added3["resolved"] == ["昨晚青梅忘了约定，她还有点在意"],
          str(added3))
    check("约定状态变成 done",
          any(n["status"] == "done" for n in app_db.get_life_notes(conv, "thread")))
    check("情绪的 tension 状态变成 done",
          any(n["status"] == "done" for n in app_db.get_life_notes(conv, "tension")))
    block = life.life_block(app_db, conv)
    check("主提示块含事实", "科技园面试" in block and "不吃香菜" in block, block[:200])
    check("主提示块含她自己最近的事", "你自己最近：尤夏下周一要交数据库作业" in block,
          block[:300])
    check("主提示块含片段", "面试前她有点紧张" in block, block[:200])
    check("已完成的约定不再挂在「还没做完」", "周末买洗衣液" not in block, block[:300])
    check("说开的情绪不再挂在「心里还搁着」", "昨晚青梅忘了约定" not in block,
          block[:300])
    payload_notes = life.notes_payload(app_db, conv)
    check("记忆接口给出事实/约定/片段/self/tension",
          len(payload_notes["facts"]) == 2 and len(payload_notes["moments"]) == 1
          and payload_notes["self"] == ["尤夏下周一要交数据库作业"]
          and payload_notes["tensions"] == [],
          str(payload_notes))
    check("记忆容量配置齐全",
          LIFE_NOTES_MAX_SELF == 8 and LIFE_NOTES_MAX_TENSIONS == 4,
          f"{LIFE_NOTES_MAX_SELF}/{LIFE_NOTES_MAX_TENSIONS}")

    # 注入主对话：她这一轮能读到【我们之间】
    conv_mem = new_conv(user)
    app_db.add_life_note(conv_mem, "fact", "青梅怕冷，冬天手总是凉的", importance=7)
    app_db.add_life_note(conv_mem, "self", "尤夏下周一要交数据库作业", importance=7)
    app_db.add_life_note(conv_mem, "tension", "昨晚那句玩笑她还没完全缓过来", importance=8)
    app_db.add_life_note(conv_mem, "thread", "周六去超市买洗衣液", importance=7)
    chat_llm = StubLLM()
    chat_mod.deepseek = chat_llm
    try:
        r = c.post("/api/chat", json={"conversation_id": conv_mem, "message": "今天好冷"})
        r.data.decode("utf-8")
    finally:
        chat_mod.deepseek = real_llm
    check("主对话提示词里带【我们之间】", "【我们之间】" in chat_llm.stream_prompt,
          chat_llm.stream_prompt[-600:])
    check("主对话能看到青梅怕冷", "青梅怕冷" in chat_llm.stream_prompt)
    check("主对话能看到她自己的事", "你自己最近：尤夏下周一要交数据库作业" in chat_llm.stream_prompt,
          chat_llm.stream_prompt[-800:])
    check("主对话能看到没过去的事（带强度）",
          "心里还搁着（有点在意）：昨晚那句玩笑她还没完全缓过来" in chat_llm.stream_prompt
          and "不用装作没事" in chat_llm.stream_prompt,
          chat_llm.stream_prompt[-800:])
    check("主对话能看到还没做完的事", "周六去超市买洗衣液" in chat_llm.stream_prompt)

    # 旧的心理点评（reflection）不再当成「记得的事」喂给主对话
    conv_old = new_conv(user)
    app_db.add_memory(conv_old, "reflection", "尤夏口头抗拒越明显，身体越会迎合", 9, 500)
    app_db.add_memory(conv_old, "observation", "青梅：我下周三有面试", 6, 500)
    old_block = life.life_block(app_db, conv_old)
    check("旧反思不注入主提示（不再让她演人设）",
          "身体越会迎合" not in old_block, old_block[:200])
    check("旧的具体观察可作过渡兜底", "面试" in old_block, old_block[:200])

    # ── 2) 新会话继承生活；fresh 才重开
    c2 = app.test_client()
    uid = make_user(c2, "life_tester")
    src = new_conv(uid, with_user=False)
    locations.switch_both(app_db, src, "公寓客厅")
    app_db.add_npc(src, "妈妈", "尤夏的母亲", "公寓客厅", "", phone=1, declared=1,
                   source="declared")
    app_db.set_prop(src, "公寓客厅", "马克杯", "窗台上")
    app_db.add_life_note(src, "fact", "青梅怕冷", importance=7)
    app_db.add_life_note(src, "self", "尤夏下周一要交数据库作业", importance=7)
    app_db.add_life_note(src, "tension", "昨晚那句玩笑还没完全过去", importance=8)
    app_db.add_life_note(src, "thread", "周六去超市", importance=7)
    app_db.add_event(src, "milestone", "旧剧情里程碑", "AI 的解读", "completed",
                     story_time="第一天 07:00")
    app_db.add_event(src, "random", "窗外下起了雨", "雨点打在空调外机上", "active",
                     story_time="第一天 10:00", tier="low")
    app_db.add_event(src, "misc", "她把衣服收了", "她把阳台的衣服收进来", "completed",
                     story_time="第一天 10:05", tier="self")
    app_db.set_contact_level(src, 2, 600)
    app_db.add_message(src, "user", "我先出门了", channel="chat", story_minutes=600)
    app_db.add_message(src, "assistant", '{"对白": "嗯。"}', channel="chat", story_minutes=601)
    app_db.set_story_minutes(src, 620)
    app_db.touch_last_seen(src, time.time() - 120)
    before = app_db.get_life_source(uid, exclude_id="")
    check("能找到上一段生活", before == src, f"{before} vs {src}")

    r = c2.post("/api/history/new", json={})
    new_id = (r.get_json() or {}).get("id", "")
    info = r.get_json() or {}
    check("新会话不是新世界", bool(new_id) and info.get("continued_from") == src,
          str(info))
    check("家/地点继承", "公寓客厅" in locations.list_names(app_db, new_id)
          and app_db.get_current_location(new_id) == "公寓客厅")
    check("两人当前位置继承", app_db.get_player_location(new_id) == "公寓客厅")
    check("妈妈跟过来了", any(n["name"] == "妈妈" for n in app_db.get_npcs(new_id)))
    check("东西继承", any(p["name"] == "马克杯" and "窗台" in p["state"]
                          for p in app_db.get_props(new_id, "公寓客厅")))
    check("生活记忆继承", any(n["text"] == "青梅怕冷"
                              for n in app_db.get_life_notes(new_id, "fact")))
    check("约定继承", any(n["text"] == "周六去超市"
                          for n in app_db.get_life_notes(new_id, "thread")))
    check("她自己的事与没过去的事也继承",
          any(n["text"] == "尤夏下周一要交数据库作业"
              for n in app_db.get_life_notes(new_id, "self"))
          and any(n["text"] == "昨晚那句玩笑还没完全过去"
                  and n["status"] == "open"
                  for n in app_db.get_life_notes(new_id, "tension")))
    check("接触程度继承", app_db.get_contact_level(new_id)[0] == 2)
    check("时钟接着走", app_db.get_story_minutes(new_id) >= 620,
          str(app_db.get_story_minutes(new_id)))
    life_evs = [e["title"] for e in app_db.get_life_events(new_id, limit=20)]
    check("真实近况继承、旧剧情解读不继承",
          "窗外下起了雨" in life_evs and "她把衣服收了" in life_evs
          and "旧剧情里程碑" not in life_evs, str(life_evs))
    check("聊天记录不复制（新的一页）", app_db.get_messages(new_id) == [])
    check("新会话不再调用「分析历史」初始化", app_db.is_events_initialized(new_id))

    r = c2.post("/api/history/new", json={"fresh": True})
    fresh_id = (r.get_json() or {}).get("id", "")
    check("fresh 才是重新开始", bool(fresh_id) and fresh_id != new_id)
    check("fresh 没有继承地点", app_db.get_location_names(fresh_id) == [])
    check("fresh 没有继承记忆", app_db.get_life_notes(fresh_id) == [])
    check("旧生活没有被 fresh 改坏", app_db.get_life_source(uid) == src)

    # ── 3) presence：GET 不清零离开时间；离线先结算再推进
    c3 = app.test_client()
    uid3 = make_user(c3, "presence_tester")
    conv3 = new_conv(uid3)
    old_seen = time.time() - 2 * 3600
    app_db.touch_last_seen(conv3, old_seen)
    c3.get(f"/api/history/{conv3}")
    c3.get(f"/api/scene/{conv3}")
    check("打开历史/场景不会把「离开多久」清零",
          abs(app_db.get_last_seen_at(conv3) - old_seen) < 2,
          str(app_db.get_last_seen_at(conv3)))

    app_db.set_last_user_at(conv3, time.time())
    gap_seen = {}
    real_settle = chat_mod.offline.settle

    def fake_settle(db, conv_id, deepseek, now_minutes, api_key=None, force=False):
        gap_seen["gap"] = chat_mod.offline.gap_minutes(db, conv_id, now_minutes)
        return 0

    chat_mod.offline.settle = fake_settle
    try:
        res = c3.post(f"/api/idle/{conv3}").get_json() or {}
    finally:
        chat_mod.offline.settle = real_settle
    check("idle 结算前 gap 还是 2 小时（没有先 touch）",
          gap_seen.get("gap", 0) >= 115, str(gap_seen))
    check("结算后 presence 才推进",
          time.time() - app_db.get_last_seen_at(conv3) < 5,
          str(time.time() - app_db.get_last_seen_at(conv3)))
    check("idle 响应照常带时间", res.get("sync_at", 0) > 0, str(res))

    # 用户消息也带上真实故事时间
    conv_t = new_conv(uid3)
    chat_mod.deepseek = StubLLM()
    try:
        r = c3.post("/api/chat", json={"conversation_id": conv_t, "message": "现在几点"})
        r.data.decode("utf-8")
    finally:
        chat_mod.deepseek = real_llm
    user_rows = [m for m in app_db.get_messages(conv_t) if m["role"] == "user"]
    check("用户消息带 story_minutes", bool(user_rows) and user_rows[-1]["story_minutes"] > 0,
          str(user_rows[-1]["story_minutes"] if user_rows else None))

    # ── 4) 内容机器停机：atmosphere 不再总结故事/写旁白/搬人
    conv_atm = new_conv(user)
    app_db.set_last_user_at(conv_atm, time.time())
    app_db.set_last_yuxia_at(conv_atm, time.time(), "chat")
    before_events = len(app_db.get_recent_events(conv_atm, limit=100))
    before_loc = app_db.get_player_location(conv_atm)
    before_state = [m for m in app_db.get_messages(conv_atm) if m["channel"] == "state"]
    atm_llm = StubLLM()
    real_random = chat_mod.should_run_random_event
    chat_mod.should_run_random_event = lambda *a, **k: False
    chat_mod.deepseek = atm_llm
    try:
        r = c.post(f"/api/atmosphere/{conv_atm}",
                   json={"msg_count": 5, "is_push_cmd": True})
        kinds = [e.get("type") for e in sse(r.data.decode("utf-8"))]
    finally:
        chat_mod.should_run_random_event = real_random
        chat_mod.deepseek = real_llm
    check("atmosphere 正常结束", "done" in kinds, str(kinds))
    check("不再自动写故事进展/里程碑",
          len(app_db.get_recent_events(conv_atm, limit=100)) == before_events,
          str([e["title"] for e in app_db.get_recent_events(conv_atm, limit=100)][-5:]))
    check("不再每轮生成旁白",
          len([m for m in app_db.get_messages(conv_atm) if m["channel"] == "state"])
          == len(before_state))
    check("不会因为聊天里提到别处就被搬走",
          app_db.get_player_location(conv_atm) == before_loc)
    check("没有「事件总结/生成中」这类生成器自白",
          not any(t in ("event_organizing", "story_summary", "reflections") for t in kinds),
          str(kinds))
    check("没有额外模型调用（生活记忆未到时机、自主还在等待）", atm_llm.calls == 0,
          f"calls={atm_llm.calls}")
    check("should_run_event_summary 默认永远 False",
          events.should_run_event_summary(conv_atm, app_db, True, 50, []) is False)

    # ── 5) 节奏：空会话不主动、none 退避、最多连发两条
    check("等待第一段 3 分钟", AUTONOMY_WAIT_FIRST_SECONDS == 180,
          str(AUTONOMY_WAIT_FIRST_SECONDS))
    check("最多连发 2 条", AUTONOMY_MAX_CONSECUTIVE == 2,
          str(AUTONOMY_MAX_CONSECUTIVE))
    check("连发上限按 1 小时窗算", AUTONOMY_STREAK_WINDOW_SECONDS == 3600,
          str(AUTONOMY_STREAK_WINDOW_SECONDS))
    check("none 退避从 10 分钟起步", AUTONOMY_NONE_WAIT_FIRST_SECONDS == 600,
          str(AUTONOMY_NONE_WAIT_FIRST_SECONDS))
    check("页面轮询放慢到 20 秒", IDLE_POLL_SECONDS == 20, str(IDLE_POLL_SECONDS))

    conv_empty = app_db.create_conversation(uid3)
    locations.ensure_defaults(app_db, conv_empty)
    empty_llm = StubLLM()
    check("空会话（她还没听青梅说过话）不主动表演",
          autonomy.maybe_act(app_db, conv_empty, empty_llm, 600, "", idle=True) is None)
    check("空会话不调用模型", empty_llm.calls == 0, str(empty_llm.calls))

    conv_wait = new_conv(user)
    app_db.set_last_user_at(conv_wait, time.time())
    app_db.set_last_yuxia_at(conv_wait, time.time(), "chat")
    wait_llm = StubLLM()
    check("刚说完话不会马上再追一句",
          autonomy.maybe_act(app_db, conv_wait, wait_llm, 600, "", idle=True) is None)
    check("等待期不调用模型", wait_llm.calls == 0, str(wait_llm.calls))

    conv_none = new_conv(user)
    # 让她有机会问模型（距玩家上一句超过防抖间隔），但还没到「刚说完话」的等待期
    app_db.set_last_user_at(conv_none, time.time() - 60)
    none_llm = StubLLM('{"action": "none", "text": "", "location": ""}')
    check("模型说没事就真的不打扰",
          autonomy.maybe_act(app_db, conv_none, none_llm, 600, "", idle=True) is None)
    tail = app_db.get_autonomy_tail(conv_none)
    check("none 会记进流水（用于退避）",
          bool(tail) and tail[-1].get("action") == "none", str(tail[-1:]))
    need, _at = autonomy._wait_seconds_needed(app_db, conv_none)
    check("none 之后下一次至少等 10 分钟", need >= AUTONOMY_NONE_WAIT_FIRST_SECONDS,
          str(need))

    # ── 6) 近况只留真实事件；旧解读不进提示词
    conv_ev = new_conv(user)
    for et, title, tier, status in [
        ("milestone", "剥好的蛋被吃掉了", "", "completed"),
        ("emotional_shift", "尤夏嘴硬心软", "", "active"),
        ("time_advance", "清晨闲聊到正午", "", "completed"),
        ("misc", "AI 的解读", "", "active"),
        ("random", "窗外下雨了", "low", "active"),
        ("scene_change", "青梅去了厨房", "", "active"),
        ("misc", "她把衣服收了", "self", "completed"),
    ]:
        app_db.add_event(conv_ev, et, title, "", status,
                         story_time="第一天 07:00", tier=tier)
    life_titles = [e["title"] for e in app_db.get_life_events(conv_ev, limit=20)]
    check("近况只留真实发生过的事",
          set(life_titles) == {"窗外下雨了", "青梅去了厨房", "她把衣服收了"},
          str(life_titles))
    block = world_context.recent_events_block(app_db, conv_ev, limit=10)
    check("最近的解读事件不再喂回给她",
          "剥好的蛋" not in block and "嘴硬心软" not in block, block[:200])
    check("真实近况（世界/转场）仍会喂回给她",
          "窗外下雨了" in block and "青梅去了厨房" in block, block[:200])
    check("她自己做的事不当成「世界发生的事」回灌",
          "她把衣服收了" not in block, block[:200])

    # ── 7) NPC：叫「尤夏/可爱尤夏」的不是第三人
    check("昵称『可爱尤夏』不是名字", npc._is_bogus_name("可爱尤夏") is True)
    check("本名『尤夏』不是名字", npc._is_bogus_name("尤夏") is True)
    conv_npc = new_conv(user, both=True)
    app_db.add_npc(conv_npc, "可爱尤夏", "尤夏", "公寓客厅", "", declared=1,
                   source="declared")
    check("误建的『可爱尤夏』不会站进现场",
          "可爱尤夏" not in npc.present_block(app_db, conv_npc, "公寓客厅"),
          npc.present_block(app_db, conv_npc, "公寓客厅"))

    # ── 8) /api/events 与 /api/history 返回生活记忆 + 真实近况；init 不再调模型
    conv_api = new_conv(user)
    app_db.add_life_note(conv_api, "fact", "青梅养过一只猫", importance=7)
    app_db.add_event(conv_api, "random", "窗外的猫", "一只猫蹲在窗台", "active",
                     story_time="第一天 08:00", tier="low")
    app_db.add_event(conv_api, "milestone", "旧的里程碑", "", "completed",
                     story_time="第一天 08:00")
    ev_res = c.get(f"/api/events/{conv_api}").get_json() or {}
    check("/api/events 返回生活记忆", ev_res.get("life_notes", {}).get("facts") == ["青梅养过一只猫"],
          str(ev_res.get("life_notes")))
    check("/api/events 只给真实近况",
          [e["title"] for e in ev_res.get("events", [])] == ["窗外的猫"],
          str([e["title"] for e in ev_res.get("events", [])]))
    hist = c.get(f"/api/history/{conv_api}").get_json() or {}
    check("/api/history 也带生活记忆",
          hist.get("life_notes", {}).get("facts") == ["青梅养过一只猫"])
    init_res = c.post(f"/api/events/init/{conv_api}").get_json() or {}
    check("events/init 不再让 AI 分析历史", init_res.get("success") is True
          and [e["title"] for e in init_res.get("events", [])] == ["窗外的猫"],
          str(init_res))

    # ── 9) 指代修正：她的动作里「他」应写成「她」
    conv_pron = new_conv(user)
    chat_mod.deepseek = StubLLM('{"动作": "把杯子往他那边推了推"}')
    try:
        r = c.post("/api/chat", json={"conversation_id": conv_pron, "message": "给我"})
        r.data.decode("utf-8")
    finally:
        chat_mod.deepseek = real_llm
    acts = [m["content"] for m in app_db.get_messages(conv_pron) if m["channel"] == "action"]
    check("动作里的「他」被改成「她」", bool(acts) and "他" not in acts[0], str(acts))

    # ── 9b) v8.3：接触不再要她每轮自报；没写时由小判定补，门控仍生效
    class ContactStub:
        def __init__(self, verdict="2"):
            self.verdict = verdict
            self.contact_calls = 0
            self.stream_prompt = ""

        def chat_stream(self, messages, system_prompt="", api_key_override=None, temperature=0.7):
            self.stream_prompt = system_prompt
            yield '{"对白": "……嗯。"}'

        def chat_sync(self, messages, system_prompt="", **kw):
            if "身体接触程度" in (system_prompt or ""):
                self.contact_calls += 1
                return self.verdict
            return "{}"

    conv_auto = new_conv(user, place="公寓客厅", both=True, with_user=False)
    app_db.set_story_minutes(conv_auto, 700)
    app_db.add_message(conv_auto, "user", "抱紧一点", channel="chat")
    stub_auto = ContactStub("2")
    chat_mod.deepseek = stub_auto
    try:
        r = c.post("/api/chat", json={"conversation_id": conv_auto, "message": "抱紧一点"})
        r.data.decode("utf-8")
    finally:
        chat_mod.deepseek = real_llm
    level, at = app_db.get_contact_level(conv_auto)
    check("她没写接触时，小判定会补上真实程度", level == 2 and at > 0,
          f"{level}@{at}")
    check("判定确实被调用了", stub_auto.contact_calls >= 1, str(stub_auto.contact_calls))
    allowed, why = events.event_gate(app_db, conv_auto, at + 1)
    check("补判出的亲密仍会让世界安静", allowed is False and "亲密" in why, why)

    # 她若自己写了 `接触`（旧格式/显式声明），以她为准，不再多判一次
    conv_decl = new_conv(user, place="公寓客厅", both=True, with_user=False)
    stub_decl = ContactStub("0")
    stub_decl.chat_stream = lambda *a, **k: iter(['{"对白": "……嗯。", "接触": "亲密"}'])
    chat_mod.deepseek = stub_decl
    try:
        r = c.post("/api/chat", json={"conversation_id": conv_decl, "message": "抱紧一点"})
        r.data.decode("utf-8")
    finally:
        chat_mod.deepseek = real_llm
    check("她显式写了接触时以她为准", app_db.get_contact_level(conv_decl)[0] == 2)
    # 开聊前那一次「还没有任何声明」的初始判定最多 1 次；回复后因为她自己写了就不再补判
    check("显式声明后回复后不再补判", stub_decl.contact_calls <= 1,
          str(stub_decl.contact_calls))

    with open(os.path.join(ROOT, "yuxia_prompt.txt"), encoding="utf-8") as f:
        prompt = f.read()
    check("人设不再要求每轮自报接触", "每条回复都带一个" not in prompt
          and "给系统看" not in prompt, prompt[-900:])
    check("人设不再写死「我不会把她推开」", "我不会把她推开" not in prompt)
    check("人设允许沉默/不必每轮接梗", "沉默和停顿是允许的" in prompt,
          prompt[-1200:])
    check("人设说明动作不是每轮都要", "大多数回合不需要动作" in prompt)
    check("人设说明身体有边界", "身体是我的，不是随时开放的" in prompt)
    check("人设提到【我们之间】", "【我们之间】" in prompt)
    check("人设比 v7.15 短（< 8000 字符）", len(prompt) < 8000, str(len(prompt)))
    check("事实上限有封顶", LIFE_NOTES_MAX_FACTS == 12, str(LIFE_NOTES_MAX_FACTS))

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
