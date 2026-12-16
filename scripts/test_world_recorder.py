"""世界记录员（v8.5）：她只说话/做事，世界登记交给记录员

覆盖：
1. 主提示不再要求她填 道具/物件/人物/说话人/对谁/状态/接触
2. 记录员读到的道具、新物件、新人物、状态、接触真的落地
3. 异地：记录员判断动作碰到青梅 → 动作被丢掉；自己的动作照收
4. 手机里别人发的消息：记录员认出说话人，正文前缀被剥掉
5. 她显式写了的字段优先，记录员不覆盖
6. 记录员失败/乱写时：主回复照常落库，接触判定退回小判定
7. 纯文本回复（非 JSON）时，记录员读到的世界变化仍能落地
"""
import json
import os
import sys
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8")

import core.database as database  # noqa: E402

tmp = os.path.join(ROOT, ".testtmp", "recorder_" + uuid.uuid4().hex[:6])
os.makedirs(tmp, exist_ok=True)
database.DB_PATH = os.path.join(tmp, "chat.db")

from app import app, db as app_db            # noqa: E402
from core.auth import generate_token         # noqa: E402
import core.locations as locations           # noqa: E402
import routes.chat_routes as chat_mod        # noqa: E402
import services.npc as npc                   # noqa: E402
import services.world_recorder as recorder   # noqa: E402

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


class RecorderStub:
    """主回复（chat_stream）+ 记录员/接触小判定（chat_sync）"""

    def __init__(self, reply, observer=None, classifier="{}", raise_observer=False):
        self.reply = reply
        self.observer = observer
        self.classifier = classifier
        self.raise_observer = raise_observer
        self.stream_prompt = ""
        self.observer_calls = 0
        self.observer_prompts = []
        self.classifier_calls = 0

    def chat_stream(self, messages, system_prompt="", api_key_override=None, temperature=0.7):
        self.stream_prompt = system_prompt
        yield self.reply

    def chat_sync(self, messages, system_prompt="", **kw):
        sp = system_prompt or ""
        if "记录员" in sp:
            self.observer_calls += 1
            self.observer_prompts.append((sp, messages))
            if self.raise_observer:
                raise RuntimeError("记录员挂了")
            if isinstance(self.observer, str):
                return self.observer
            return json.dumps(self.observer if self.observer is not None else {}, ensure_ascii=False)
        if "身体接触程度" in sp:
            self.classifier_calls += 1
            return self.classifier
        return "{}"


def new_conv(user, yuxia, player, story=600):
    conv = app_db.create_conversation(user)
    locations.ensure_defaults(app_db, conv)
    app_db.set_current_location(conv, yuxia)
    app_db.set_player_location(conv, player)
    app_db.set_story_minutes(conv, story)
    # 让开聊前的「从没判定过」预判不触发：本轮只观察记录员/回复后补判
    app_db.set_contact_level(conv, 0, story)
    return conv


def actions_of(conv):
    return [m["content"] for m in app_db.get_messages(conv)
            if m.get("channel") == "action"]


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

    # ── 0) 提示词边界：主提示只留说话/动作/表情/心情；记录员提示有登记项
    conv0 = new_conv(user, "公寓客厅", "公寓客厅")
    app_db.set_prop(conv0, "公寓客厅", "马克杯", "桌上")
    obs0 = {"接触": "无", "对谁": "", "道具": [], "物件": [], "人物": [],
            "说话人": "", "状态": ""}
    stub0 = RecorderStub('{"对白": "嗯。"}', obs0)
    chat_once(conv0, "在吗", stub0)
    prompt0 = stub0.stream_prompt
    check("主提示仍让她写对白/消息/动作/表情包/心情",
          all(k in prompt0 for k in ("对白", "消息", "动作", "表情包", "心情")))
    for bad in ("对谁", "道具", "物件", "人物", "说话人"):
        check(f"主提示不再让她填「{bad}」", bad not in prompt0,
              prompt0[-600:])
    check("主提示不再让她带状态/接触字段",
          "带一个「状态」字段" not in prompt0 and "带一个 `状态` 字段" not in prompt0
          and "每条回复都带一个" not in prompt0)
    obs_prompt = recorder.WORLD_RECORDER_PROMPT
    check("记录员提示要求七项登记",
          all(k in obs_prompt for k in ("接触", "对谁", "道具", "物件", "人物", "说话人", "状态")))
    check("记录员提示不扫关键词、强调拿不准就不写",
          "拿不准就不写" in obs_prompt and "不要解释" in obs_prompt)
    check("主提示让手机里的别人消息写明谁发的",
          "妈妈：到楼下了" in prompt0 and "手机里别人发的消息" in prompt0)
    check("主提示不再说给她填表用的状态字段", "不用自己报" in prompt0)

    # ── 1) 她只说话/动作；记录员读出道具、新物件、新人物、状态、接触
    conv1 = new_conv(user, "公寓客厅", "公寓客厅")
    app_db.set_prop(conv1, "公寓客厅", "马克杯", "桌上")
    # 跨轮消歧：别处的旧东西、之前出现过的人也要在记录员的上下文里
    app_db.set_prop(conv1, "厨房", "保温杯", "灶台边")
    npc.ensure_person(app_db, conv1, "室友小周", role="室友", location="厨房")
    obs1 = {
        "接触": "碰到",
        "对谁": "",
        "道具": [{"名字": "马克杯", "状态": "窗台上，杯口朝外"}],
        "物件": [{"名字": "快递箱", "状态": "鞋柜边，写着青梅的名字，还没拆"}],
        "人物": [{"名字": "妈妈", "身份": "尤夏的母亲", "电话": True}],
        "说话人": "",
        "状态": "兴奋",
    }
    stub1 = RecorderStub('{"对白": "嗯。", "动作": "把马克杯搁到窗台上"}', obs1)
    evs1 = chat_once(conv1, "你刚才在干嘛", stub1)
    check("聊天正常结束", any(e.get("type") == "done" for e in evs1),
          str([e.get("type") for e in evs1]))
    check("记录员被调用一次", stub1.observer_calls == 1, str(stub1.observer_calls))
    check("记录员给了接触后，不再额外补判",
          stub1.classifier_calls == 0, str(stub1.classifier_calls))
    props1 = {p["name"]: p["state"] for p in app_db.get_props(conv1, "公寓客厅")}
    check("道具状态被动作改掉", props1.get("马克杯") == "窗台上，杯口朝外", str(props1))
    check("新物件真的落库", "快递箱" in props1 and "还没拆" in props1.get("快递箱", ""), str(props1))
    contacts1 = app_db.get_phone_contacts(conv1)
    check("新人物成为电话联系人",
          [p["name"] for p in contacts1] == ["妈妈"] and contacts1[0]["phone"] == 1,
          str(contacts1))
    check("状态由记录员落地", app_db.get_yuxia_state(conv1) == "兴奋",
          app_db.get_yuxia_state(conv1))
    check("接触由记录员落地", app_db.get_contact_level(conv1)[0] == 1,
          str(app_db.get_contact_level(conv1)))
    check("动作照常落库并推给前端",
          any("马克杯" in a for a in actions_of(conv1))
          and any(e.get("type") == "yuxia_action" for e in evs1),
          str(actions_of(conv1)))
    obs_msg = stub1.observer_prompts[0][1][0]["content"]
    check("记录员看到了已有道具和这一轮回复",
          "马克杯" in obs_msg and "把马克杯搁到窗台上" in obs_msg, obs_msg[-500:])
    check("跨轮消歧：记录员看得到别处的旧东西",
          "最近出现过的东西" in obs_msg and "保温杯" in obs_msg and "厨房" in obs_msg,
          obs_msg[-700:])
    check("跨轮消歧：记录员看得到之前出现过的人",
          "最近出现过的人" in obs_msg and "室友小周" in obs_msg, obs_msg[-700:])
    check("记录员提示要求沿用旧名字、不要新建近名",
          "那个箱子" in recorder.WORLD_RECORDER_PROMPT
          and "不要新建近名" in recorder.WORLD_RECORDER_PROMPT)

    # ── 2) 异地：记录员判断动作碰到青梅 → 动作不成立；自己的动作照收
    conv2 = new_conv(user, "公寓客厅", "厨房")
    stub2 = RecorderStub('{"动作": "把杯子递给她"}',
                         {"接触": "无", "对谁": "青梅"})
    chat_once(conv2, "你在干嘛", stub2)
    check("异地碰到青梅的动作被记录员拦下", not actions_of(conv2), str(actions_of(conv2)))
    check("异地无接触时不触发额外接触判定", stub2.classifier_calls == 0,
          str(stub2.classifier_calls))

    conv2b = new_conv(user, "公寓客厅", "厨房")
    stub2b = RecorderStub('{"动作": "靠着窗台，把袖口卷起来"}',
                          {"接触": "无", "对谁": ""})
    chat_once(conv2b, "你在干嘛", stub2b)
    check("异地自己做的事照收",
          any("靠着窗台" in a for a in actions_of(conv2b)), str(actions_of(conv2b)))

    # ── 3) 在一起时，碰到青梅的动作保留
    conv3 = new_conv(user, "公寓客厅", "公寓客厅")
    stub3 = RecorderStub('{"动作": "把杯子递给她", "对白": "给你。"}',
                         {"接触": "碰到", "对谁": "青梅"})
    chat_once(conv3, "水给我", stub3)
    check("当面时碰到青梅的动作保留",
          any("递给她" in a for a in actions_of(conv3)), str(actions_of(conv3)))

    # ── 4) 手机里别人说话：记录员认出说话人，正文前缀被剥掉
    conv4 = new_conv(user, "尤夏的房间", "青梅的房间")
    stub4 = RecorderStub(
        '{"消息": "妈妈：到楼下了，别下来接"}',
        {"接触": "无", "说话人": "妈妈",
         "人物": [{"名字": "妈妈", "身份": "尤夏的母亲", "电话": True}]})
    chat_once(conv4, "你那边怎么了", stub4)
    phone4 = app_db.get_phone_messages(conv4)
    mom4 = [m for m in phone4 if (m.get("speaker") or "") == "妈妈"]
    check("手机消息带上了说话人",
          len(mom4) == 1 and mom4[0]["content"] == "到楼下了，别下来接",
          str(phone4))
    check("说话人登记成电话联系人",
          any(p["name"] == "妈妈" for p in app_db.get_phone_contacts(conv4)))

    # ── 5) 她显式写的字段优先，记录员不覆盖
    conv5 = new_conv(user, "公寓客厅", "公寓客厅")
    stub5 = RecorderStub(
        '{"对白": "嗯。", "接触": "无", "物件": [{"名字": "旧盒子", "状态": "桌上"}]}',
        {"接触": "亲密", "物件": [{"名字": "新盒子", "状态": "别处"}]})
    chat_once(conv5, "在吗", stub5)
    names5 = {p["name"] for p in app_db.get_props(conv5, "公寓客厅")}
    check("显式接触声明优先（记录员不覆盖）",
          app_db.get_contact_level(conv5)[0] == 0, str(app_db.get_contact_level(conv5)))
    check("显式物件优先，记录员的重复物件不落库",
          "旧盒子" in names5 and "新盒子" not in names5, str(names5))

    # ── 6) 记录员挂了：主回复照常落库，接触判定退回小判定
    conv6 = new_conv(user, "公寓客厅", "公寓客厅")
    stub6 = RecorderStub('{"对白": "……嗯。"}', observer=None,
                         classifier="2", raise_observer=True)
    evs6 = chat_once(conv6, "抱一下", stub6)
    rows6 = [m for m in app_db.get_messages(conv6)
             if m["channel"] == "chat" and m["role"] == "assistant"]
    check("记录员挂了主回复仍在", bool(rows6) and "嗯" in rows6[0]["content"],
          str(rows6))
    check("记录员挂了仍有 done", any(e.get("type") == "done" for e in evs6))
    check("记录员挂了 → 接触小判定兜底",
          app_db.get_contact_level(conv6)[0] == 2 and stub6.classifier_calls >= 1,
          f"{app_db.get_contact_level(conv6)} / cls={stub6.classifier_calls}")

    # ── 7) 记录员乱写：非法字段被丢掉，不污染世界
    conv7 = new_conv(user, "公寓客厅", "公寓客厅")
    stub7 = RecorderStub(
        '{"对白": "嗯。"}',
        {"接触": "量子态", "对谁": "路人", "道具": [{"名字": "", "状态": "x"}],
         "人物": [{"名字": "尤夏", "身份": "她自己"}], "说话人": "尤夏", "状态": "量子态"},
        classifier="0")
    chat_once(conv7, "在吗", stub7)
    bad_props7 = [p["name"] for p in app_db.get_props(conv7, "公寓客厅")
                  if p["name"] in ("", "x")]
    bad_npcs7 = [n["name"] for n in app_db.get_npcs(conv7) if n["name"] in ("尤夏", "路人")]
    check("非法接触/状态被忽略（退回小判定）",
          app_db.get_contact_level(conv7)[0] == 0 and stub7.classifier_calls >= 1,
          f"{app_db.get_contact_level(conv7)} / cls={stub7.classifier_calls}")
    check("非法道具/人物/说话人不落库", not bad_props7 and not bad_npcs7,
          f"{bad_props7} / {bad_npcs7}")

    # ── 8) 纯文本回复（没按 JSON）：记录员读到的实体仍落地
    conv8 = new_conv(user, "公寓客厅", "公寓客厅")
    stub8 = RecorderStub("……嗯。", {"接触": "无", "状态": "饥饿",
                                      "物件": [{"名字": "外卖袋", "状态": "门口地上"}]})
    chat_once(conv8, "吃了吗", stub8)
    rows8 = [m for m in app_db.get_messages(conv8)
             if m["channel"] == "chat" and m["role"] == "assistant"]
    check("纯文本回复照常落库", bool(rows8) and "嗯" in rows8[0]["content"], str(rows8))
    props8 = {p["name"]: p["state"] for p in app_db.get_props(conv8, "公寓客厅")}
    check("纯文本回复时记录员的实体也落地",
          "外卖袋" in props8, str(props8))
    check("纯文本回复时记录员的状态也落地",
          app_db.get_yuxia_state(conv8) == "饥饿", app_db.get_yuxia_state(conv8))

    print()
    if FAILED:
        print("失败 %d 项:" % len(FAILED))
        for f in FAILED:
            print(" -", f)
        sys.exit(1)
    print("全部通过")


if __name__ == "__main__":
    main()
