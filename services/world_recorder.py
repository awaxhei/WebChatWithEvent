# -*- coding: utf-8 -*-
"""世界记录员（v8.5）：把世界登记从她嘴里拿走。

v8.3 之前，她每轮都要在 JSON 里填 `接触`/`对谁`/`道具`/`物件`/`人物`/`说话人`/
`状态`——本来是系统该做的事，却变成了她的填表负担，也污染了她的说话。

现在她只负责：对白/消息、动作、表情包、心情。
这一轮里世界发生了什么（东西挪了、新东西/新人出现了、手机里谁在说话、
身体贴到什么程度、她饿不饿），由这个小的观察调用从对话里读出来，
再交给既有的实体/接触/状态模块落地。

她如果还按旧习惯写了那些字段，`_persist_reply` 仍然认，而且以她写的为准；
这里只补她没写的。记录员失败/超时/输出不规范时返回 {}，主回复照常落库，
接触判定退回原来的小判定（见 routes/chat_routes.py）。
"""
import json
import re

import core.props as props
import services.intimacy as intimacy
import services.npc as npc
import services.state_engine as state_engine
from config import (
    WORLD_RECORDER_ENABLED, WORLD_RECORDER_LOOKBACK, WORLD_RECORDER_MAX_TOKENS,
    WORLD_RECORDER_PROMPT,
)

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


def _readable(row):
    """库里的消息 → 一句人话（给记录员看上下文）"""
    content = (row.get("content") or "").strip()
    channel = row.get("channel") or "chat"
    if channel == "chat" and content.startswith("{"):
        try:
            obj = json.loads(content)
            if isinstance(obj, dict):
                parts = [str(obj.get(k) or "") for k in ("对白", "动作", "消息", "表情包")]
                return " ".join(p for p in parts if p).strip() or content
        except Exception:
            return content
    if channel == "action":
        return f"（动作）{content}"
    if channel == "phone":
        speaker = (row.get("speaker") or "").strip()
        return f"{speaker}：{content}" if speaker else content
    if channel == "state":
        return f"（神态）{content}"
    return content


def _json_objects(text):
    """从模型输出里捞出所有能解析的 JSON 对象（允许它没按一行一条写）"""
    out = []
    i, n = 0, len(text or "")
    dec = json.JSONDecoder()
    while i < n:
        j = text.find("{", i)
        if j < 0:
            break
        try:
            obj, end = dec.raw_decode(text[j:])
        except Exception:
            i = j + 1
            continue
        if isinstance(obj, dict):
            out.append(obj)
        i = j + end
    return out


def _flatten_reply(raw):
    """把她的原始输出压成记录员好读的几行（保留「妈妈：……」这类前缀）"""
    objs = _json_objects(raw)
    if not objs:
        return (raw or "").strip()[:800]
    lines = []
    keys = ("对白", "消息", "动作", "表情包", "心情", "接触", "对谁",
            "道具", "物件", "人物", "说话人", "状态")
    for obj in objs:
        for key in keys:
            val = obj.get(key)
            if val in (None, "", []):
                continue
            if isinstance(val, (list, dict)):
                val = json.dumps(val, ensure_ascii=False)
            lines.append(f"- {key}：{val}")
    return "\n".join(lines) or (raw or "").strip()[:800]


def _parse(raw):
    if not raw or str(raw).startswith("[生成失败"):
        return None
    text = _FENCE_RE.sub("", str(raw).strip())
    try:
        data = json.loads(text)
    except Exception:
        j = text.find("{")
        k = text.rfind("}")
        if j < 0 or k <= j:
            return None
        try:
            data = json.loads(text[j:k + 1])
        except Exception:
            return None
    return data if isinstance(data, dict) else None


def _entries(data, key, max_n):
    raw = data.get(key)
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get("名字") or item.get("name") or "").strip()[:20]
        if not name:
            continue
        rec = {"名字": name}
        if key == "人物":
            role = str(item.get("身份") or item.get("role") or "").strip()[:30]
            if role:
                rec["身份"] = role
            if item.get("电话") or item.get("phone"):
                rec["电话"] = True
            if item.get("离开") or item.get("leave") or item.get("gone"):
                rec["离开"] = True
            if "后果" in item or "note" in item:
                rec["后果"] = str(item.get("后果") if "后果" in item
                                 else item.get("note") or "").strip()[:60]
        else:
            state = str(item.get("状态") or item.get("state") or "").strip()[:80]
            if state:
                rec["状态"] = state
            if item.get("消失") or item.get("gone"):
                rec["消失"] = True
            if "后果" in item or "consequence" in item:
                rec["后果"] = str(item.get("后果") if "后果" in item
                                 else item.get("consequence") or "").strip()[:60]
        out.append(rec)
        if len(out) >= max_n:
            break
    return out


def clean_fields(data):
    """只收认识的字段，并做长度/取值校验；返回可直接交给 _persist_reply 的字典。"""
    if not isinstance(data, dict):
        return {}
    out = {}
    contact = str(data.get("接触") or "").strip()
    if contact and intimacy.parse_marker(contact) is not None:
        out["接触"] = contact
    target = str(data.get("对谁") or "").strip()
    if target and ("青梅" in target or target in ("你", "对方", "她")):
        out["对谁"] = "青梅"
    for key, cap in (("道具", 6), ("物件", 6), ("人物", 4)):
        items = _entries(data, key, cap)
        if items:
            out[key] = items
    speaker = str(data.get("说话人") or "").strip()[:20]
    if speaker and not npc._is_bogus_name(speaker):
        out["说话人"] = speaker
    state = str(data.get("状态") or "").strip()
    if state in state_engine.STATES:
        out["状态"] = state
    return out


def observe(db, conv_id, deepseek, raw_reply, yuxia_loc, co_located,
            now_minutes, api_key=None):
    """看这一轮新发生的事，返回世界登记字段（`接触`/`对谁`/`道具`/`物件`/`人物`/`说话人`/`状态`）。

    任何失败都返回 {}，不抛异常：主回复不因记录员坏了而消失或变慢到不可用。
    """
    if not WORLD_RECORDER_ENABLED or deepseek is None:
        return {}
    raw_text = (raw_reply or "").strip()
    if not raw_text:
        return {}
    try:
        rows = [m for m in db.get_messages(conv_id)
                if (m.get("channel") or "chat") in ("chat", "phone", "action", "state")]
    except Exception:
        rows = []
    rows = rows[-max(2, int(WORLD_RECORDER_LOOKBACK)):]
    try:
        player_loc = db.get_player_location(conv_id) or ""
    except Exception:
        player_loc = ""

    ctx = [
        f"【此刻】尤夏在{yuxia_loc or '某处'}，青梅在{player_loc or '某处'}；"
        + ("两人在一起。" if co_located else "两人不在一起。")
    ]
    try:
        block = props.block(db, conv_id, yuxia_loc)
        if block:
            ctx.append(block)
    except Exception:
        pass
    # 跨轮消歧：她只说「那个箱子/刚才的杯子」时，记录员得知道别处还有哪些东西
    try:
        all_props = db.get_all_props(conv_id, limit=25)
        if all_props:
            parts = []
            for p in all_props:
                state = (p.get("state") or "").strip()
                cq = (p.get("consequence") or "").strip()
                desc = "；".join(x for x in (state, f"后果：{cq}" if cq else "") if x)
                parts.append(f"{p['name']}（{p.get('location') or '某处'}"
                             + (f"：{desc}" if desc else "") + "）")
            ctx.append("【最近出现过的东西】" + "、".join(parts))
    except Exception:
        pass
    try:
        present = npc.present_block(db, conv_id, yuxia_loc)
        if present:
            ctx.append(present)
        contacts = npc.contacts_block(db, conv_id)
        if contacts:
            ctx.append(contacts)
        # 跨轮消歧：不在场的、在别处的、之前来过的人
        people = [p for p in db.get_npcs(conv_id)
                  if not npc._is_bogus_name(p.get("name"))]
        if people:
            parts = []
            for p in people[:15]:
                where = "电话" if p.get("phone") else (p.get("location") or "某处")
                note = (p.get("note") or "").strip()
                parts.append(f"{p['name']}（{where}" + (f"｜{note}" if note else "") + "）")
            ctx.append("【最近出现过的人】" + "、".join(parts))
    except Exception:
        pass
    if rows:
        history = "\n".join(
            f"{'青梅' if m.get('role') == 'user' else '尤夏'}：{_readable(m)}"
            for m in rows)
        ctx.append("【最近的对话】\n" + history)
    ctx.append("【尤夏这一轮刚说的话/做的事】\n" + _flatten_reply(raw_text))
    user_msg = "\n\n".join(ctx) + "\n\n请记录这一轮里确实发生的变化；只输出 JSON。"

    try:
        raw = deepseek.chat_sync(
            [{"role": "user", "content": user_msg}],
            system_prompt=WORLD_RECORDER_PROMPT,
            temperature=0.1,
            api_key_override=api_key,
            max_tokens=WORLD_RECORDER_MAX_TOKENS,
            thinking=False,
        )
    except Exception as e:
        print(f"[世界记录] 调用失败: {e}")
        return {}
    if not raw or str(raw).startswith("[生成失败"):
        return {}
    data = _parse(raw)
    if not data:
        return {}
    fields = clean_fields(data)
    if fields:
        print(f"[世界记录] {json.dumps(fields, ensure_ascii=False)}")
    return fields
