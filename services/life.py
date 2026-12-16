# -*- coding: utf-8 -*-
"""生活记忆（v19 / v21）：记住「你们之间」真正会用上的事。

不是把每句话都存成记忆，而是隔几句回头看一眼：
- fact：关于青梅的稳定事实、偏好、习惯、重要日子
- self：关于尤夏自己的事（她的课/作业/想买的东西/小目标）——她不是只围着青梅转
- thread：还没做完 / 说好了 / 正在等的事（可以关闭）
- moment：值得留下的相处片段、只有两个人懂的梗
- tension：两个人之间还没过去、还没说开的情绪（可以说开/关闭）

这些会拼成一小段【我们之间】放进她的对话提示词，也会在新会话继承生活时带走。
旧的 memories 表保留作历史档案；对话模型不再读逐句流水。
"""
import difflib
import json
import re

import core.clock as clock
from config import (
    LIFE_NOTES_ENABLED, LIFE_NOTES_EVERY_USER_MESSAGES, LIFE_NOTES_LOOKBACK_MESSAGES,
    LIFE_NOTES_MAX_FACTS, LIFE_NOTES_MAX_SELF, LIFE_NOTES_MAX_THREADS,
    LIFE_NOTES_MAX_MOMENTS, LIFE_NOTES_MAX_TENSIONS, LIFE_NOTES_PROMPT,
)

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)
_PUNCT_RE = re.compile(r"[\s，。、！？…~～,.!?\"'“”‘’（）()「」【】:：;；—\-]+")
_GENERIC = {"好", "嗯", "哦", "好的", "知道了", "没什么", "随便", "都行", "哈哈"}


def _readable(row):
    """库里的消息 → 一句人话（她当面存的是 JSON，手机/动作是纯文本）"""
    content = (row.get("content") or "").strip()
    channel = row.get("channel") or "chat"
    if channel == "chat" and content.startswith("{"):
        try:
            obj = json.loads(content)
            if isinstance(obj, dict):
                return " ".join(str(obj.get(k) or "") for k in ("对白", "动作", "消息")).strip() or content
        except Exception:
            return content
    if channel == "action":
        return f"（动作）{content}"
    if channel == "phone":
        speaker = (row.get("speaker") or "").strip()
        return f"{speaker}：{content}" if speaker else content
    return content


def _norm(text):
    return _PUNCT_RE.sub("", (text or "")).lower()


def _similar(a, b):
    """两句说的是不是同一件事：包含关系或高相似度（短句上 SequenceMatcher 足够）"""
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if len(na) >= 4 and len(nb) >= 4 and (na in nb or nb in na):
        return True
    return difflib.SequenceMatcher(None, na, nb).ratio() >= 0.78


def _clean(text, limit=60):
    t = str(text or "").strip().strip('"“”「」『』 ')
    t = re.sub(r"\s+", " ", t)
    if len(t) > limit:
        t = t[:limit].rstrip("，、,；; ")
    if not t or _norm(t) in {_norm(g) for g in _GENERIC}:
        return ""
    return t


def _parse(raw):
    if not raw or str(raw).startswith("[生成失败"):
        return None
    text = _FENCE_RE.sub("", str(raw).strip())
    try:
        data = json.loads(text)
    except Exception:
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            return None
        try:
            data = json.loads(m.group(0))
        except Exception:
            return None
    return data if isinstance(data, dict) else None


def _existing(db, conv_id):
    facts = db.get_life_notes(conv_id, kind="fact", limit=80)
    self_notes = db.get_life_notes(conv_id, kind="self", limit=80)
    threads = db.get_life_notes(conv_id, kind="thread", limit=80)
    moments = db.get_life_notes(conv_id, kind="moment", limit=80)
    tensions = db.get_life_notes(conv_id, kind="tension", limit=80)
    return facts, threads, moments, self_notes, tensions


def _notes_text(facts, threads, moments, self_notes, tensions):
    lines = []
    if facts:
        lines.append("关于青梅：")
        lines += [f"- {n['text']}" for n in reversed(facts)]
    if self_notes:
        lines.append("尤夏自己的事：")
        lines += [f"- {n['text']}" for n in reversed(self_notes)]
    open_threads = [n for n in threads if n.get("status") == "open"]
    if open_threads:
        lines.append("还没做完/说好的：")
        lines += [f"- {n['text']}" for n in reversed(open_threads)]
    open_tensions = [n for n in tensions if n.get("status") == "open"]
    if open_tensions:
        lines.append("还没过去的事（tensions）：")
        lines += [f"- {n['text']}" for n in reversed(open_tensions)]
    if moments:
        lines.append("最近留下的片段：")
        lines += [f"- {n['text']}" for n in reversed(moments[:6])]
    return "\n".join(lines) or "（还没有）"


def _merge(db, conv_id, data, now_minutes):
    """把模型提炼出来的东西落库：去重、封顶、关闭已完成的事、说开已过去的情绪。"""
    facts, threads, moments, self_notes, tensions = _existing(db, conv_id)
    added = {"facts": [], "self": [], "threads": [], "done": [],
             "tensions": [], "resolved": [], "moments": []}

    def _list(key):
        items = data.get(key) or []
        if not isinstance(items, list):
            return []
        return [x for x in items if isinstance(x, str)]

    # 1) 先处理 done：把已有的开放 thread 关掉
    for raw in _list("done"):
        text = _clean(raw)
        if not text:
            continue
        for old in threads:
            if old.get("status") == "open" and _similar(text, old["text"]):
                db.update_life_note(old["id"], status="done")
                old["status"] = "done"
                added["done"].append(old["text"])
                break

    # 1b) resolved：把已经说开/真的过去的 tension 关掉
    for raw in _list("resolved"):
        text = _clean(raw)
        if not text:
            continue
        for old in tensions:
            if old.get("status") == "open" and _similar(text, old["text"]):
                db.update_life_note(old["id"], status="done")
                old["status"] = "done"
                added["resolved"].append(old["text"])
                break

    # 2) 新 thread：和已有（含已关闭）重复的不再加；已关闭的重新打开
    open_now = [n for n in threads if n.get("status") == "open"]
    for raw in _list("threads"):
        text = _clean(raw)
        if not text:
            continue
        hit = next((n for n in threads if _similar(text, n["text"])), None)
        if hit:
            if hit.get("status") != "open":
                db.update_life_note(hit["id"], status="open", text=text)
                hit["status"] = "open"
                added["threads"].append(text)
            continue
        if len(open_now) >= LIFE_NOTES_MAX_THREADS:
            continue
        db.add_life_note(conv_id, "thread", text, status="open",
                         importance=7, story_minutes=now_minutes)
        open_now.append({"text": text, "status": "open"})
        threads.append({"text": text, "status": "open"})
        added["threads"].append(text)

    # 2b) 新 tension：和已有重复的不再加；之前说开的又冒出来就重新打开
    open_t = [n for n in tensions if n.get("status") == "open"]
    for raw in _list("tensions"):
        text = _clean(raw)
        if not text:
            continue
        hit = next((n for n in tensions if _similar(text, n["text"])), None)
        if hit:
            if hit.get("status") != "open":
                db.update_life_note(hit["id"], status="open", text=text)
                hit["status"] = "open"
                added["tensions"].append(text)
            continue
        if len(open_t) >= LIFE_NOTES_MAX_TENSIONS:
            continue
        db.add_life_note(conv_id, "tension", text, status="open",
                         importance=8, story_minutes=now_minutes)
        open_t.append({"text": text, "status": "open"})
        tensions.append({"text": text, "status": "open"})
        added["tensions"].append(text)

    # 3) facts / self / moments：只增不删，去重 + 封顶
    for kind, key, cap, importance in (
            ("fact", "facts", LIFE_NOTES_MAX_FACTS, 7),
            ("self", "self", LIFE_NOTES_MAX_SELF, 7),
            ("moment", "moments", LIFE_NOTES_MAX_MOMENTS, 8)):
        if kind == "fact":
            existing = facts
        elif kind == "self":
            existing = self_notes
        else:
            existing = moments
        for raw in _list(key):
            text = _clean(raw)
            if not text:
                continue
            if any(_similar(text, n["text"]) for n in existing):
                continue
            if len(existing) >= cap:
                continue
            db.add_life_note(conv_id, kind, text, importance=importance,
                             story_minutes=now_minutes)
            existing.append({"text": text})
            added[key].append(text)

    return added


def extract(db, conv_id, deepseek, now_minutes, api_key=None, force=False):
    """攒够几句就提炼一次生活记忆；返回新增内容（没有/未到时机返回 None）。"""
    if not LIFE_NOTES_ENABLED or deepseek is None:
        return None
    try:
        user_count = db.get_message_count(conv_id)
        marker = db.get_life_notes_marker(conv_id)
    except Exception:
        return None
    if not force and user_count - marker < LIFE_NOTES_EVERY_USER_MESSAGES:
        return None
    rows = [m for m in db.get_messages(conv_id)
            if (m.get("channel") or "chat") in ("chat", "phone", "action")]
    rows = rows[-LIFE_NOTES_LOOKBACK_MESSAGES:]
    if len(rows) < 3:
        return None

    facts, threads, moments, self_notes, tensions = _existing(db, conv_id)
    recent_text = "\n".join(
        f"{'青梅' if m['role'] == 'user' else '尤夏'}：{_readable(m)}" for m in rows)
    user_msg = (
        f"【现在】{clock.format_time(now_minutes)}\n"
        f"【已有记忆】\n{_notes_text(facts, threads, moments, self_notes, tensions)}\n\n"
        f"【最近的对话】\n{recent_text}\n\n"
        "请提炼这次新出现/发生变化的内容；只输出 JSON。"
    )
    try:
        raw = deepseek.chat_sync(
            [{"role": "user", "content": user_msg}],
            system_prompt=LIFE_NOTES_PROMPT,
            temperature=0.3,
            api_key_override=api_key,
            max_tokens=700,
            thinking=False,
        )
    except Exception as e:
        print(f"[生活记忆] 提炼失败: {e}")
        return None

    # 调用过就把标记推到当前位置：失败也等下一批消息再试，别每轮重试烧钱
    try:
        db.set_life_notes_marker(conv_id, user_count)
    except Exception:
        pass
    data = _parse(raw)
    if not data:
        return None
    added = _merge(db, conv_id, data, now_minutes)
    if any(added.values()):
        print(f"[生活记忆] +fact{len(added['facts'])} +self{len(added['self'])} "
              f"+thread{len(added['threads'])} +moment{len(added['moments'])} "
              f"+tension{len(added['tensions'])} "
              f"-done{len(added['done'])} -resolved{len(added['resolved'])}")
    return added if any(added.values()) else None


def life_block(db, conv_id, limit_moments=4):
    """给对话主提示词的一小段【我们之间】；还没有生活记忆时退回旧的重要记忆。"""
    try:
        facts = db.get_life_notes(conv_id, kind="fact", limit=LIFE_NOTES_MAX_FACTS)
        self_notes = db.get_life_notes(conv_id, kind="self", limit=LIFE_NOTES_MAX_SELF)
        threads = db.get_life_notes(conv_id, kind="thread", status="open",
                                    limit=LIFE_NOTES_MAX_THREADS)
        moments = db.get_life_notes(conv_id, kind="moment", limit=limit_moments)
        tensions = db.get_life_notes(conv_id, kind="tension", status="open",
                                     limit=LIFE_NOTES_MAX_TENSIONS)
    except Exception:
        return ""
    if facts or threads or moments or self_notes or tensions:
        lines = ["【我们之间】（你都记得；不用刻意提起，合适的时候自然会想到。"
                 "「心里还搁着」的事没过去就不用装作没事，真的说开了再放下）"]
        lines += [f"- 心里还搁着：{n['text']}" for n in reversed(tensions)]
        lines += [f"- 你自己最近：{n['text']}" for n in reversed(self_notes)]
        lines += [f"- 青梅：{n['text']}" for n in reversed(facts)]
        lines += [f"- 说好的/还没做完：{n['text']}" for n in reversed(threads)]
        lines += [f"- 最近：{n['text']}" for n in reversed(moments)]
        return "\n".join(lines)
    # 过渡期兜底：从旧记忆流里挑高重要度的（反思优先）
    try:
        old = db.get_important_memories(conv_id, min_importance=5, limit=4)
    except Exception:
        old = []
    if not old:
        return ""
    lines = ["【你记得的旧事】（零散记得一些，不用全说出来）"]
    for m in old:
        text = (m.get("text") or "").strip()
        if text:
            lines.append(f"- {text}")
    return "\n".join(lines)


def notes_payload(db, conv_id):
    """给界面/接口看的记忆：近况面板与调试用。"""
    try:
        facts = db.get_life_notes(conv_id, kind="fact", limit=LIFE_NOTES_MAX_FACTS)
        self_notes = db.get_life_notes(conv_id, kind="self", limit=LIFE_NOTES_MAX_SELF)
        threads = db.get_life_notes(conv_id, kind="thread", limit=LIFE_NOTES_MAX_THREADS + 4)
        moments = db.get_life_notes(conv_id, kind="moment", limit=LIFE_NOTES_MAX_MOMENTS)
        tensions = db.get_life_notes(conv_id, kind="tension", status="open",
                                     limit=LIFE_NOTES_MAX_TENSIONS)
    except Exception:
        return {"facts": [], "self": [], "threads": [], "moments": [], "tensions": []}
    return {
        "facts": [n["text"] for n in reversed(facts)],
        "self": [n["text"] for n in reversed(self_notes)],
        "threads": [{"text": n["text"], "status": n.get("status", "open")}
                    for n in reversed(threads)],
        "moments": [n["text"] for n in reversed(moments)],
        "tensions": [n["text"] for n in reversed(tensions)],
    }
