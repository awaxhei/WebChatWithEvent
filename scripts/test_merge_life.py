"""旧会话合并成单一时间线（v9.0）

覆盖：
1. 以最早 life_start_date 为起点：旧会话消息/事件按真实时间换算，当前生活整体后移
2. 消息按时间线重排重建（id 顺序 = 时间顺序），历史/近况/上下文都读得对
3. 地点/物件/人物/生活记忆合并：当前优先、去重、封顶、跳过已完成的事
4. 日程表按天数平移；接触时间同步后移
5. 旧会话默认删除（只留一条时间线）；delete_sources=false 可保留
6. API 权限校验与返回（max_message_id 供客户端重置通知游标）
7. 旧消息没有 story_minutes 时用 created_at 兜底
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

tmp = os.path.join(ROOT, ".testtmp", "merge_" + uuid.uuid4().hex[:6])
os.makedirs(tmp, exist_ok=True)
database.DB_PATH = os.path.join(tmp, "chat.db")

from app import app, db as app_db            # noqa: E402
from core.auth import generate_token         # noqa: E402
import core.clock as clock                   # noqa: E402
import core.locations as locations           # noqa: E402
import services.life as life                 # noqa: E402
import services.life_merge as life_merge     # noqa: E402

FAILED = []


def check(name, cond, extra=""):
    print(("PASS  " if cond else "FAIL  ") + name + (f"  [{extra}]" if extra and not cond else ""))
    if not cond:
        FAILED.append(name)


def main():
    app.config["TESTING"] = True
    user = app_db.get_user("awaxhei")["id"]
    c = app.test_client()
    c.set_cookie("auth_token", generate_token(user))

    # ── 当前生活（12-13 开始；当前 10:00） ──
    target = app_db.create_conversation(user)
    locations.ensure_defaults(app_db, target)
    locations.switch_both(app_db, target, "公寓客厅")
    app_db.set_life_start_date(target, "2026-12-13")
    app_db.set_story_minutes(target, 600)
    app_db.add_message(target, "user", "今天在吗", channel="chat", story_minutes=600)
    app_db.add_message(target, "assistant", '{"对白": "在。"}', channel="chat",
                       story_minutes=601)
    app_db.set_prop(target, "公寓客厅", "马克杯", "桌上，新的")
    app_db.add_npc(target, "妈妈", "尤夏的母亲", "公寓客厅", phone=0, declared=1,
                   source="declared")
    app_db.set_contact_level(target, 2, 600)
    app_db.add_life_note(target, "fact", "青梅怕冷", importance=7, story_minutes=600)
    app_db.add_event(target, "random", "窗外的雨", "雨点打在窗上", "active",
                     story_time="第一天 09:00", tier="low")
    app_db.set_day_schedule(target, 0, json.dumps({"yuxia": [], "qingmei": []}))
    app_db.set_day_schedule(target, 1, json.dumps({"yuxia": [], "qingmei": []}))
    app_db.set_schedule_sync_key(target, "old-key")

    # ── 旧会话 A（12-10 开始） ──
    src_a = app_db.create_conversation(user)
    locations.ensure_defaults(app_db, src_a)
    locations.switch_both(app_db, src_a, "公寓客厅")
    app_db.set_life_start_date(src_a, "2026-12-10")
    app_db.write_prop = None
    app_db.set_prop(src_a, "公寓客厅", "马克杯", "旧的")
    app_db.set_prop(src_a, "厨房", "保温杯", "灶台边")
    app_db.add_location(src_a, "图书馆角落", private=1)
    app_db.add_npc(src_a, "室友小周", "室友", "厨房", declared=1, source="declared")
    app_db.add_life_note(src_a, "fact", "青梅怕冷", importance=7, story_minutes=600)
    app_db.add_life_note(src_a, "fact", "青梅不吃香菜", importance=7, story_minutes=600)
    app_db.add_life_note(src_a, "tension", "旧心结：那天的话还没过去", importance=8,
                         story_minutes=600, intensity=2)
    app_db.add_life_note(src_a, "thread", "已经做完的事", status="done", importance=7,
                         story_minutes=600)
    app_db.add_message(src_a, "user", "旧事一问", channel="chat", story_minutes=600)
    app_db.add_message(src_a, "assistant", '{"对白": "记得。"}', channel="chat",
                       story_minutes=601)
    app_db.add_message(src_a, "assistant", "她把旧书合上", channel="action",
                       story_minutes=602)
    app_db.add_event(src_a, "random", "旧日事件", "楼下有人在搬东西", "active",
                     story_time="第一天 08:00", tier="low")
    app_db.set_day_schedule(src_a, 0, json.dumps({"yuxia": [{"start": 0, "end": 60,
                                                             "activity": "旧日程",
                                                             "location": "厨房"}]}))
    # 一条没有 story_minutes 的更早消息：按 created_at 兜底
    with app_db._get_conn() as conn:
        conn.execute(
            "INSERT INTO messages(conversation_id, role, content, channel, scene,"
            " story_minutes, speaker, created_at) VALUES(?,?,?,?,?,?,?,?)",
            (src_a, "user", "更早的一句", "chat", "公寓客厅", 0, "",
             "2026-12-10 07:30:00"))

    # ── 旧会话 B（12-12 开始） ──
    src_b = app_db.create_conversation(user)
    locations.ensure_defaults(app_db, src_b)
    locations.switch_both(app_db, src_b, "公寓客厅")
    app_db.set_life_start_date(src_b, "2026-12-12")
    app_db.set_prop(src_b, "公寓客厅", "雨伞", "门边")
    app_db.add_life_note(src_b, "self", "尤夏下周一要交数据库作业", importance=7,
                         story_minutes=540)
    app_db.add_life_note(src_b, "moment", "旧片段：一起煮面", importance=8,
                         story_minutes=540)
    app_db.add_message(src_b, "user", "第二段生活", channel="chat", story_minutes=540)
    app_db.add_message(src_b, "assistant", '{"对白": "嗯。"}', channel="chat",
                       story_minutes=541)
    app_db.add_event(src_b, "scene_change", "去了图书馆", "她背着包出门", "completed",
                     story_time="第一天 09:30", tier="self")

    # ── 权限：另一个用户不能合并 ──
    import hashlib
    app_db.sync_accounts({"other_user": hashlib.sha256(b"pw").hexdigest()})
    other = app_db.get_user("other_user")["id"]
    c2 = app.test_client()
    c2.set_cookie("auth_token", generate_token(other))
    r_deny = c2.post("/api/history/merge", json={"target_id": target,
                                                 "source_ids": [src_a]})
    check("别人的会话不能合并", r_deny.status_code in (403, 404), str(r_deny.status_code))

    # ── 正式通过 API 合并 ──
    r = c.post("/api/history/merge", json={"target_id": target,
                                           "source_ids": [src_a, src_b],
                                           "delete_sources": True})
    info = r.get_json() or {}
    check("合并接口成功", r.status_code == 200 and info.get("success") is True, str(info))
    check("接口返回合并统计",
          info.get("messages") == 8 and info.get("events") == 3
          and info.get("deleted_sources") is True, str(info))

    # 旧会话删除，只剩目标
    convs = app_db.get_conversations(user)
    check("旧会话已删除，只剩一条生活", [x["id"] for x in convs] == [target],
          str([x["id"] for x in convs]))

    # 时间线起点 = 最早；现在时间/接触时间同步后移
    row = app_db.get_conversation_row(target)
    check("生活起点提前到最早的 12-10", row["life_start_date"] == "2026-12-10", str(row))
    check("接触时间跟着后移 3 天", app_db.get_contact_level(target)[1] == 600 + 3 * 1440,
          str(app_db.get_contact_level(target)))
    check("日程同步 key 已清空", (row.get("schedule_sync_key") or "") == "", row.get("schedule_sync_key"))
    check("日程表按天数平移（3、4）",
          sorted(d["day"] for d in app_db.get_day_schedules(target)) == [3, 4],
          str(app_db.get_day_schedules(target)))
    check("旧会话的日程没并进来", all(d["day"] >= 3 for d in app_db.get_day_schedules(target)))

    # 消息：按时间线排序重建；id 顺序 = 时间顺序；真实日期不变
    msgs = app_db.get_messages(target)
    times = [m["story_minutes"] for m in msgs]
    check("消息数量 = 当前 2 + A 4 + B 2", len(msgs) == 8, str(len(msgs)))
    check("消息按时间线非降序且有先后",
          times == [450, 600, 601, 602, 3420, 3421, 4920, 4921],
          str(times))
    check("没有 story_minutes 的旧消息用 created_at 兜底",
          msgs[0]["content"] == "更早的一句" and msgs[0]["story_minutes"] == 450,
          f"{msgs[0]['content']}@{msgs[0]['story_minutes']}")
    check("旧消息内容/通道保留",
          any(m["content"] == "她把旧书合上" and m["channel"] == "action" for m in msgs)
          and any(m["content"] == "第二段生活" for m in msgs))
    check("当前消息整体后移 3 天、顺序在最后",
          msgs[-2]["content"] == "今天在吗" and msgs[-2]["story_minutes"] == 600 + 4320,
          str([(m["content"], m["story_minutes"]) for m in msgs[-3:]]))
    # 旧消息真实日期 = 原日期（用新起点 + 新分钟还原）
    from datetime import date, timedelta
    base = date.fromisoformat("2026-12-10")
    d_old = base + timedelta(days=450 // 1440)
    d_now = base + timedelta(days=(600 + 4320) // 1440)
    check("旧消息的真实日期保持 12-10",
          d_old.isoformat() == "2026-12-10" and (450 % 1440) == 7 * 60 + 30,
          f"{d_old} {450 % 1440}")
    check("当前消息的真实日期保持 12-13",
          d_now.isoformat() == "2026-12-13" and ((600 + 4320) % 1440) == 600,
          f"{d_now} {(600 + 4320) % 1440}")

    # 通过历史接口读：顺序与重建后一致
    hist = c.get(f"/api/history/{target}").get_json()
    htimes = [m["story_minutes"] for m in hist["messages"]]
    check("历史接口按时间线返回", htimes == times, str(htimes))

    # 事件：按时间重排，story_time 已换算
    evs = app_db.get_life_events(target, limit=20)
    titles = [e["title"] for e in evs]
    check("近况按时间顺序：旧日事件→去了图书馆→窗外的雨",
          titles == ["旧日事件", "去了图书馆", "窗外的雨"], str(titles))
    check("事件 story_time 换算到新时间线",
          evs[0]["story_time"] == clock.format_time(480)
          and evs[1]["story_time"] == clock.format_time(2 * 1440 + 570)
          and evs[2]["story_time"] == clock.format_time(540 + 4320),
          str([e["story_time"] for e in evs]))

    # 物件：当前优先、旧会话补缺
    props_target = {p["name"]: p["state"] for p in app_db.get_props(target, "公寓客厅")}
    check("同名物件当前生活优先", props_target.get("马克杯") == "桌上，新的", str(props_target))
    check("旧会话的新物件补进来",
          props_target.get("雨伞") == "门边"
          and any(p["name"] == "保温杯" for p in app_db.get_props(target, "厨房")),
          str(props_target))
    check("旧会话的自定义地点并进来", "图书馆角落" in app_db.get_location_names(target))

    # 人物：妈妈保留；室友补进来
    npcs_text = app_db.get_npcs(target)
    names = {n["name"] for n in npcs_text}
    check("旧会话的人物并进来且不重复", names == {"妈妈", "室友小周"}, str(names))

    # 生活记忆：去重、带强度、跳过已完成的事
    notes = app_db.get_life_notes(target, limit=100)
    by_text = {n["text"]: n for n in notes}
    check("旧事实去重（青梅怕冷只留一条）",
          sum(1 for n in notes if n["text"] == "青梅怕冷") == 1, str([n["text"] for n in notes]))
    check("旧会话事实/self/片段带过来",
          "青梅不吃香菜" in by_text and "尤夏下周一要交数据库作业" in by_text
          and "旧片段：一起煮面" in by_text, str(list(by_text)))
    check("心结带强度带过来",
          "旧心结：那天的话还没过去" in by_text
          and int(by_text["旧心结：那天的话还没过去"]["intensity"]) == 2,
          str(by_text.get("旧心结：那天的话还没过去")))
    check("已完成的约定不并进来", "已经做完的事" not in by_text)
    check("记忆接口仍能读出合并后的内容",
          "青梅不吃香菜" in life.notes_payload(app_db, target)["facts"]
          and life.notes_payload(app_db, target)["tensions"],
          str(life.notes_payload(app_db, target)))

    # ── delete_sources=false：保留旧会话，只复制 ──
    src_c = app_db.create_conversation(user)
    locations.ensure_defaults(app_db, src_c)
    locations.switch_both(app_db, src_c, "公寓客厅")
    app_db.set_life_start_date(src_c, "2026-12-14")
    app_db.add_message(src_c, "user", "只复制不删", channel="chat", story_minutes=540)
    r2 = c.post("/api/history/merge", json={"target_id": target, "source_ids": [src_c],
                                            "delete_sources": False})
    info2 = r2.get_json() or {}
    check("delete_sources=false 保留旧会话",
          info2.get("deleted_sources") is False
          and app_db.get_conversation_row(src_c) is not None,
          str(info2))
    check("不删模式也把消息并进来",
          any(m["content"] == "只复制不删" for m in app_db.get_messages(target)))

    print()
    if FAILED:
        print("失败 %d 项:" % len(FAILED))
        for f in FAILED:
            print(" -", f)
        sys.exit(1)
    print("全部通过")


if __name__ == "__main__":
    main()
