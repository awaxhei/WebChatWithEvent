"""后果闭环 / 心结强度 / 和好流程（v9.0）

覆盖：
1. 物件的后果：出现→写进提示词→处理完清掉；东西消失/被带走会从清单移除
2. 人物的后果：出现→写进现场/联系人提示词→离开→再出现时还是同一个人（保留后果）
3. 心结强度：1/2/3 写入、提示词按强度显示、气消一点只降强度不新增一条
4. 说开/认真道歉：resolved 关掉心结，不再挂在【我们之间】
5. 自动和好判定：有心结时每轮多看一眼，解开后不再多调用；SSE 推 life_notes
"""
import json
import os
import sys
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8")

import core.database as database  # noqa: E402

tmp = os.path.join(ROOT, ".testtmp", "closure_" + uuid.uuid4().hex[:6])
os.makedirs(tmp, exist_ok=True)
database.DB_PATH = os.path.join(tmp, "chat.db")

from app import app, db as app_db            # noqa: E402
from core.auth import generate_token         # noqa: E402
import core.locations as locations           # noqa: E402
import routes.chat_routes as chat_mod        # noqa: E402
import services.entities as entities         # noqa: E402
import services.life as life                 # noqa: E402
import services.npc as npc                   # noqa: E402
import core.props as props                   # noqa: E402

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
    """主回复 + 记录员 + 接触判定 + 生活记忆"""

    def __init__(self, reply='{"对白": "嗯。"}', observer=None, life_payload=None):
        self.reply = reply
        self.observer = observer if observer is not None else {}
        self.life_payload = life_payload
        self.stream_prompt = ""
        self.life_calls = 0
        self.observer_calls = 0

    def chat_stream(self, messages, system_prompt="", api_key_override=None, temperature=0.7):
        self.stream_prompt = system_prompt
        yield self.reply

    def chat_sync(self, messages, system_prompt="", **kw):
        sp = system_prompt or ""
        if "记录员" in sp:
            self.observer_calls += 1
            return json.dumps(self.observer, ensure_ascii=False)
        if "身体接触程度" in sp:
            return "0"
        if "整理" in sp and "记忆" in sp:
            self.life_calls += 1
            if self.life_payload is None:
                return "{}"
            return json.dumps(self.life_payload, ensure_ascii=False)
        return "{}"


def new_conv(user, place="公寓客厅", both=True, story=600):
    conv = app_db.create_conversation(user)
    locations.ensure_defaults(app_db, conv)
    if both:
        locations.switch_both(app_db, conv, place)
    app_db.set_story_minutes(conv, story)
    app_db.set_contact_level(conv, 0, story)
    return conv


def main():
    app.config["TESTING"] = True
    user = app_db.get_user("awaxhei")["id"]
    c = app.test_client()
    c.set_cookie("auth_token", generate_token(user))
    real_llm = chat_mod.deepseek

    def chat_once(conv, message, stub):
        chat_mod.deepseek = stub
        try:
            r = c.post("/api/chat", json={"conversation_id": conv, "message": message})
            return sse(r.data.decode("utf-8"))
        finally:
            chat_mod.deepseek = real_llm

    # ── 1) 物件后果：写、保留、清掉、消失
    conv1 = new_conv(user)
    app_db.set_prop(conv1, "公寓客厅", "马克杯", "桌上")
    entities.remember_props(app_db, conv1, "公寓客厅", [
        {"名字": "马克杯", "状态": "掉在地上，碎了", "后果": "要扫干净，还得买新的"}])
    got = app_db.get_props(conv1, "公寓客厅")[0]
    check("物件后果落库", got.get("consequence") == "要扫干净，还得买新的", str(got))
    block1 = props.block(app_db, conv1, "公寓客厅")
    check("提示词里带物件后果", "后果：要扫干净" in block1 and "马克杯" in block1, block1)

    # 只改位置/状态、不写后果：旧后果保留（还没处理完）
    entities.remember_props(app_db, conv1, "公寓客厅", [
        {"名字": "马克杯", "状态": "碎片扫到墙角"}])
    got = app_db.get_props(conv1, "公寓客厅")[0]
    check("只改状态时保留旧后果", got.get("consequence") == "要扫干净，还得买新的", str(got))

    # 明确写空后果 = 处理完了
    entities.remember_props(app_db, conv1, "公寓客厅", [
        {"名字": "马克杯", "状态": "碎片扔掉了", "后果": ""}])
    got = app_db.get_props(conv1, "公寓客厅")[0]
    check("空后果表示处理完", got.get("consequence") == "", str(got))
    check("提示词里不再挂后果", "后果：" not in props.block(app_db, conv1, "公寓客厅"))

    # 东西消失：从清单移除
    app_db.set_prop(conv1, "公寓客厅", "外卖袋", "桌上")
    entities.remember_props(app_db, conv1, "公寓客厅", [{"名字": "外卖袋", "消失": True}])
    check("消失的东西从清单移除",
          all(p["name"] != "外卖袋" for p in app_db.get_props(conv1, "公寓客厅")),
          str(app_db.get_props(conv1, "公寓客厅")))

    # 通过记录员走一遍完整链路（道具后果 + 人物后果）
    conv2 = new_conv(user)
    app_db.set_prop(conv2, "公寓客厅", "薄毯", "沙发扶手上")
    obs2 = {
        "接触": "无",
        "道具": [{"名字": "薄毯", "状态": "掉在地上，沾了灰", "后果": "要拍灰/洗一下"}],
        "人物": [{"名字": "妈妈", "身份": "尤夏的母亲", "后果": "说好周三来送汤"}],
    }
    stub2 = StubLLM('{"对白": "毯子掉了。", "动作": "弯腰把毯子捡起来"}', obs2)
    chat_once(conv2, "毯子怎么掉地上了", stub2)
    blanket = [p for p in app_db.get_props(conv2, "公寓客厅") if p["name"] == "薄毯"][0]
    check("记录员写进道具后果", blanket.get("consequence") == "要拍灰/洗一下", str(blanket))
    mom = app_db.find_npc(conv2, "妈妈")
    check("记录员写进人物后果", mom and mom.get("note") == "说好周三来送汤", str(mom))
    present = npc.present_block(app_db, conv2, "公寓客厅")
    check("现场提示词带人物后果", "妈妈" in present and "说好周三来送汤" in present, present)

    # 人走了：不再站在现场；再来时还是同一个人（保留后果）
    stub2b = StubLLM('{"对白": "妈妈走了。", "动作": "送到门口"}',
                     {"接触": "无", "人物": [{"名字": "妈妈", "离开": True}]})
    chat_once(conv2, "妈妈走了吗", stub2b)
    check("人物离开后不在现场",
          "妈妈" not in npc.present_block(app_db, conv2, "公寓客厅"),
          npc.present_block(app_db, conv2, "公寓客厅"))
    check("离开的人不在 active 名单",
          all(n["name"] != "妈妈" for n in app_db.get_npcs(conv2)))
    stub2c = StubLLM('{"对白": "妈妈又来了。"}', {"接触": "无", "人物": [{"名字": "妈妈"}]})
    chat_once(conv2, "妈妈又来了？", stub2c)
    mom_again = app_db.find_npc(conv2, "妈妈")
    check("离开的人再出现时复活为同一个人",
          mom_again and mom_again["id"] == mom["id"] and mom_again.get("note") == "说好周三来送汤",
          str(mom_again))

    # ── 2) 心结强度：3 → 降为 1，不新增条目；说开后关闭
    conv3 = new_conv(user)
    app_db.add_message(conv3, "user", "昨晚你答应我的事又忘了", channel="chat", story_minutes=580)
    app_db.add_message(conv3, "assistant", '{"对白": "……尤夏不是故意的。"}',
                       channel="chat", story_minutes=581)
    app_db.add_message(conv3, "user", "算了，我有点难过", channel="chat", story_minutes=582)
    life_llm = StubLLM(life_payload={
        "facts": [], "self": [], "threads": [], "done": [],
        "tensions": [{"text": "青梅忘了答应的事，尤夏真的有点难过", "强度": 3}],
        "resolved": [], "moments": [],
    })
    added = life.extract(app_db, conv3, life_llm, 600, force=True)
    check("心结按强度落库",
          added and app_db.count_life_notes(conv3, "tension", "open") == 1
          and int(app_db.get_life_notes(conv3, "tension")[0].get("intensity")) == 3,
          str(added))
    blk3 = life.life_block(app_db, conv3)
    check("强度 3 在提示词里是「真的伤到了」", "心里还搁着（真的伤到了）" in blk3, blk3)
    check("强度 3 提醒别一两句就软",
          "不会一两句就软下来" in blk3 and "认真道歉" in blk3, blk3[:300])
    payload3 = life.notes_payload(app_db, conv3)
    check("界面记忆里带强度前缀",
          payload3["tensions"] and payload3["tensions"][0].startswith("（真的伤到了）"),
          str(payload3.get("tensions")))
    check("记忆接口给出强度明细",
          payload3["tension_details"] == [{"text": "青梅忘了答应的事，尤夏真的有点难过",
                                             "intensity": 3}],
          str(payload3.get("tension_details")))

    # 气消了一点：同一件事只降强度，不多一条
    life_llm2 = StubLLM(life_payload={
        "tensions": [{"text": "青梅忘了答应的事，尤夏真的有点难过", "强度": 1}],
        "resolved": [],
    })
    added2 = life.extract(app_db, conv3, life_llm2, 620, force=True)
    tens3 = app_db.get_life_notes(conv3, "tension", "open")
    check("降强度不新增条目",
          len(tens3) == 1 and int(tens3[0].get("intensity")) == 1, str(tens3))
    check("提示词强度跟着降", "心里还搁着（有点在意）" in life.life_block(app_db, conv3),
          life.life_block(app_db, conv3))

    # 认真道歉、说开 → resolved 关掉
    life_llm3 = StubLLM(life_payload={
        "tensions": [], "resolved": ["青梅忘了答应的事，尤夏真的有点难过"],
    })
    life.extract(app_db, conv3, life_llm3, 640, force=True)
    check("resolved 把心结关掉",
          app_db.count_life_notes(conv3, "tension", "open") == 0
          and app_db.count_life_notes(conv3, "tension", "done") == 1)
    check("说开后的心结不再出现在提示词",
          "心里还搁着" not in life.life_block(app_db, conv3))

    # ── 3) 自动和好判定：有心结时每轮多看一眼；解开后不再多调
    conv4 = new_conv(user)
    app_db.add_life_note(conv4, "tension", "昨晚那句玩笑还没过去", importance=8, intensity=2)
    app_db.add_message(conv4, "user", "昨晚是我不对", channel="chat", story_minutes=590)
    repair_stub = StubLLM('{"对白": "……知道就好。"}', observer={},
                          life_payload={"tensions": [],
                                        "resolved": ["昨晚那句玩笑还没过去"]})
    evs4 = chat_once(conv4, "对不起，昨晚是我不好，别生气了", repair_stub)
    check("认真道歉后心结被自动解开",
          app_db.count_life_notes(conv4, "tension", "open") == 0,
          str(app_db.get_life_notes(conv4, "tension")))
    check("和好结果通过 life_notes 事件推给前端",
          any(e.get("type") == "life_notes" for e in evs4),
          str([e.get("type") for e in evs4]))
    check("有心结时自动多看一眼（生活记忆调用 +1）", repair_stub.life_calls == 1,
          str(repair_stub.life_calls))

    # 解开之后再聊：不再每轮多调生活记忆
    repair_stub2 = StubLLM('{"对白": "嗯。"}', observer={}, life_payload=None)
    chat_once(conv4, "那我们还去吃火锅吗", repair_stub2)
    check("心结解开后不再每轮多调生活记忆", repair_stub2.life_calls == 0,
          str(repair_stub2.life_calls))

    # 没有心结时聊普通天：不会额外调用生活记忆
    conv5 = new_conv(user)
    normal_stub = StubLLM('{"对白": "嗯。"}', observer={}, life_payload=None)
    chat_once(conv5, "今天天气不错", normal_stub)
    check("没有心结时不做和好判定", normal_stub.life_calls == 0,
          str(normal_stub.life_calls))

    print()
    if FAILED:
        print("失败 %d 项:" % len(FAILED))
        for f in FAILED:
            print(" -", f)
        sys.exit(1)
    print("全部通过")


if __name__ == "__main__":
    main()
