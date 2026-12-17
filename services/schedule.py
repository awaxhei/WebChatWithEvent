"""尤夏与青梅的日程表（动态生成，按故事日缓存）

日程不再是写死的表：每个故事日第一次用到时，由模型根据人设、真实星期几、
最近发生的事生成当天的作息，存进 `day_schedules`，之后当天都用它。
生成失败或还没生成好时，退回一份兜底模板（和以前写死的表一样），不会卡住聊天。

每个时段（block）：

    start/end   分钟（0..1440）
    activity    在做什么（给提示词看的一句话）
    location    在哪儿（地名）
    reply       她回消息的状态：free / busy / asleep
    enterable   这段时间玩家能不能进那个地方
    tag         class / meal / rest / free / sleep / other
"""
import json
import re
import threading

import core.clock as clock
from config import SCHEDULE_MAX_TOKENS, SCHEDULE_PROMPT, LIFE_ITEMS_MAX

# 兜底模板：模型还没生成、或生成失败时用
# 起床排在 7:30 之后：早上七点她当然还在被窝里（她自己也这么说过）
FALLBACK_YUXIA = [
    (0, 7 * 60 + 30, "睡着", "尤夏的房间", "asleep", False, "sleep"),
    (7 * 60 + 30, 8 * 60, "刚起床，洗漱", "尤夏的房间", "busy", False, "morning"),
    (8 * 60, 8 * 60 + 30, "在厨房弄早饭", "厨房", "free", True, "meal"),
    (8 * 60 + 30, 11 * 60 + 40, "在上课", "大学教室", "busy", False, "class"),
    (11 * 60 + 40, 12 * 60 + 40, "在食堂吃午饭", "食堂", "free", True, "meal"),
    (12 * 60 + 40, 14 * 60, "回房间午休", "尤夏的房间", "busy", False, "rest"),
    (14 * 60, 17 * 60 + 40, "在上课", "大学教室", "busy", False, "class"),
    (17 * 60 + 40, 18 * 60 + 40, "在食堂吃晚饭", "食堂", "free", True, "meal"),
    (18 * 60 + 40, 21 * 60, "在图书馆写作业", "图书馆", "busy", False, "study"),
    (21 * 60, 23 * 60, "回公寓窝着", "公寓客厅", "free", True, "free"),
    (23 * 60, 24 * 60, "已经睡了", "尤夏的房间", "asleep", False, "sleep"),
]

FALLBACK_QINGMEI = [
    (0, 7 * 60 + 20, "睡觉", "青梅的房间", "asleep"),
    (7 * 60 + 20, 8 * 60, "洗漱、出门", "公寓玄关", "free"),
    (8 * 60, 11 * 60 + 40, "上课", "大学教室", "busy"),
    (11 * 60 + 40, 12 * 60 + 40, "午饭", "食堂", "free"),
    (12 * 60 + 40, 14 * 60, "午休", "青梅的房间", "busy"),
    (14 * 60, 17 * 60 + 40, "上课", "大学教室", "busy"),
    (17 * 60 + 40, 18 * 60 + 40, "晚饭", "食堂", "free"),
    (18 * 60 + 40, 22 * 60, "自习", "图书馆", "busy"),
    (22 * 60, 24 * 60, "回公寓", "公寓客厅", "free"),
]

VALID_REPLY = ("free", "busy", "asleep")
_inflight = {}
_lock = threading.Lock()


def day_of(minutes):
    return int(minutes) // (24 * 60)


def _fallback(who):
    if who == "yuxia":
        return [{"start": s, "end": e, "activity": a, "location": l,
                 "reply": r, "enterable": en, "tag": t}
                for s, e, a, l, r, en, t in FALLBACK_YUXIA]
    return [{"start": s, "end": e, "activity": a, "location": l,
             "reply": r, "enterable": True, "tag": "other"}
            for s, e, a, l, r in FALLBACK_QINGMEI]


def _norm_blocks(raw):
    """把模型给的时段列表洗成统一结构，按开始时间排序"""
    out = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        try:
            start = max(0, min(24 * 60, int(item.get("start"))))
            end = max(0, min(24 * 60, int(item.get("end"))))
        except (TypeError, ValueError):
            continue
        if end <= start:
            continue
        reply = str(item.get("reply") or "free")
        if reply not in VALID_REPLY:
            reply = "free"
        out.append({
            "start": start,
            "end": end,
            "activity": str(item.get("activity") or "")[:40],
            "location": str(item.get("location") or "")[:20],
            "reply": reply,
            "enterable": bool(item.get("enterable", True)),
            "tag": str(item.get("tag") or "other")[:12],
        })
    out.sort(key=lambda b: b["start"])
    return out


_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)

# v10.0：日计划小事允许留下的状态（睡眠/清醒不由小事写，免得和日程打架）
_EFFECT_STATES = ("迷糊", "兴奋", "饥饿", "饱腹", "忙碌", "感冒", "发烧")


def _parse_at(value):
    """把 at 解析成当天分钟数：支持 960 或 "16:00"；非法返回 None"""
    if isinstance(value, str):
        m = re.match(r"^\s*(\d{1,2})\s*[:：]\s*(\d{2})\s*$", value)
        if m:
            h, mm = int(m.group(1)), int(m.group(2))
            if 0 <= h <= 23 and 0 <= mm <= 59:
                return h * 60 + mm
            return None
        try:
            value = int(value.strip())
        except (TypeError, ValueError):
            return None
    try:
        at = int(value)
    except (TypeError, ValueError):
        return None
    return at if 0 <= at < 24 * 60 else None


def _norm_effect(raw):
    """日计划小事的后果：道具 / 状态 / 完成 / 新约定；多余字段丢弃"""
    if not isinstance(raw, dict):
        return {}
    out = {}
    prop = raw.get("道具")
    if isinstance(prop, dict):
        name = str(prop.get("名字") or prop.get("name") or "").strip()[:16]
        if name:
            p = {"名字": name}
            where = str(prop.get("在哪") or prop.get("location") or "").strip()[:20]
            state = str(prop.get("状态") or prop.get("state") or "").strip()[:40]
            cq = str(prop.get("后果") or prop.get("consequence") or "").strip()[:60]
            if where:
                p["在哪"] = where
            if state:
                p["状态"] = state
            if cq:
                p["后果"] = cq
            out["道具"] = p
    state = str(raw.get("状态") or "").strip()
    if state in _EFFECT_STATES:
        out["状态"] = state
    for key in ("完成", "新约定"):
        text = str(raw.get(key) or "").strip()[:60]
        if text:
            out[key] = text
    return out


def _norm_items(raw, yuxia_blocks):
    """把模型排的日计划小事洗成统一结构：0–2 件，不能落在睡觉时段。"""
    if not isinstance(raw, list):
        return []
    out, seen = [], set()
    for item in raw:
        if len(out) >= int(LIFE_ITEMS_MAX):
            break
        if not isinstance(item, dict):
            continue
        at = _parse_at(item.get("at"))
        if at is None:
            continue
        title = str(item.get("title") or "").strip()[:24]
        if not title:
            continue
        # 睡觉时段不排小事：她已经睡着了，不该「在梦里取快递」
        sleep = False
        loc = ""
        for b in yuxia_blocks or []:
            try:
                if int(b.get("start", -1)) <= at < int(b.get("end", -1)):
                    sleep = (b.get("reply") or "") == "asleep"
                    loc = str(b.get("location") or "")
                    break
            except Exception:
                continue
        if sleep:
            continue
        key = (at, title)
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "at": int(at),
            "title": title,
            "description": str(item.get("description") or "").strip()[:120],
            "location": str(item.get("location") or loc or "").strip()[:20],
            "effect": _norm_effect(item.get("effect")),
        })
    out.sort(key=lambda x: x["at"])
    return out


def sync_day_items(db, conv_id, day, payload=None):
    """把已缓存日程里的 items 同步进 day_items（新库/老数据/补生成后都走这里）。

    返回写入条数；当天已有 day_items（含已兑现的）时不重复写，避免已发生的事再演一遍。
    """
    try:
        if payload is None:
            payload = db.get_day_schedule(conv_id, day)
        data = json.loads(payload or "{}")
    except Exception:
        return 0
    if not isinstance(data, dict):
        return 0
    try:
        if db.count_day_items(conv_id, day) > 0:
            return 0
    except Exception:
        pass
    items = _norm_items(data.get("items"), data.get("yuxia") or [])
    if not items:
        return 0
    try:
        return db.replace_day_items(conv_id, int(day), items)
    except Exception as e:
        print(f"[日计划] 落库失败: {e}")
        return 0


def _parse(raw):
    """模型给的日程 JSON：容忍代码块围栏和前后多余文字"""
    text = _FENCE_RE.sub("", (raw or "").strip())
    if not text:
        return None
    try:
        data = json.loads(text)
    except Exception:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            data = json.loads(text[start:end + 1])
        except Exception:
            return None
    return data if isinstance(data, dict) else None


def _generate(db, conv_id, day, deepseek, api_key=None):
    """让模型排一天：尤夏 + 青梅各自的作息

    星期按**目标那一天**算（以前用今天，离线回补过去/未来几天时周末会被排成课表）；
    日期从这段生活的起始日推，跨会话继承后也不会错位。
    """
    import datetime

    today = datetime.date.today()
    target = today + datetime.timedelta(days=max(0, int(day)))
    try:
        started = db.get_life_start_date(conv_id) if hasattr(db, "get_life_start_date") else ""
        if started:
            target = datetime.date.fromisoformat(started[:10]) + datetime.timedelta(days=int(day))
    except Exception:
        target = today + datetime.timedelta(days=max(0, int(day)))
    info = [
        f"【故事日】第 {day + 1} 天",
        f"【真实日期】{target.isoformat()}（周{'一二三四五六日'[target.weekday()]}）",
    ]
    # v10.0：当天才第一次排班时（比如晚上才打开），今天已经过去的时间不该再排小事
    now_dt = datetime.datetime.now()
    if target == now_dt.date():
        info.append(f"【此刻】{now_dt.hour:02d}:{now_dt.minute:02d}"
                    "（今天已经过去的时间点不要再排 items；太晚就只排 0 件）")
    # 你们之间记着的事（面试、约定、还没做完的事）比旧的事件解读更值得排进日程
    try:
        import services.life as life_mod
        notes = life_mod.notes_payload(db, conv_id)
        facts, threads = notes.get("facts") or [], notes.get("threads") or []
        self_notes = notes.get("self") or []
        open_threads = [t.get("text") for t in threads if t.get("status") == "open"]
        if facts or open_threads:
            info.append("【你们之间】")
            for t in (open_threads + facts)[:6]:
                info.append(f"- {t}")
        if self_notes:
            info.append("【尤夏自己的事】")
            for t in self_notes[:4]:
                info.append(f"- {t}")
    except Exception:
        pass
    try:
        recent = [e for e in db.get_life_events(conv_id, limit=8)
                  if (e.get("tier") or "") != "self"][-5:]
    except Exception:
        recent = []
    if recent:
        info.append("【最近发生的事】")
        for e in recent:
            info.append(f"- {e.get('title')}：{e.get('description')}")
    facts = "\n".join(info)
    try:
        raw = deepseek.chat_sync(
            [{"role": "user", "content": facts}],
            system_prompt=SCHEDULE_PROMPT,
            temperature=0.6,
            api_key_override=api_key,
            max_tokens=SCHEDULE_MAX_TOKENS,
        )
    except Exception as e:
        print(f"[日程] 生成失败: {e}")
        return None
    data = _parse(raw)
    if not data:
        print(f"[日程] 解析不到 JSON，退回兜底模板：{str(raw)[:80]}")
        return None
    yuxia = _norm_blocks(data.get("yuxia"))
    qingmei = _norm_blocks(data.get("qingmei"))
    if len(yuxia) < 4:
        print(f"[日程] 时段太少（{len(yuxia)} 段），退回兜底模板")
        return None
    items = _norm_items(data.get("items"), yuxia)
    payload = {"yuxia": yuxia, "qingmei": qingmei or _fallback("qingmei"),
               "items": items}
    try:
        db.set_day_schedule(conv_id, day, json.dumps(payload, ensure_ascii=False))
    except Exception as e:
        print(f"[日程] 落库失败: {e}")
    if items:
        try:
            db.replace_day_items(conv_id, day, items)
        except Exception as e:
            print(f"[日计划] 落库失败: {e}")
    return payload


def _generate_async(db, conv_id, day, deepseek, api_key=None):
    key = (conv_id, day)
    with _lock:
        if key in _inflight:
            return
        _inflight[key] = True

    def run():
        try:
            _generate(db, conv_id, day, deepseek, api_key)
        except Exception as e:
            print(f"[日程] 后台生成失败: {e}")
        finally:
            with _lock:
                _inflight.pop(key, None)

    threading.Thread(target=run, daemon=True).start()


def ensure_day(db, conv_id, minutes, deepseek=None, api_key=None):
    """取这一天的日程；没生成过就先给兜底模板，并在后台排一份真的"""
    day = day_of(minutes)
    try:
        cached = db.get_day_schedule(conv_id, day)
    except Exception:
        cached = None
    if cached:
        try:
            data = json.loads(cached)
            if isinstance(data, dict) and data.get("yuxia"):
                return data
        except Exception:
            pass
    if deepseek is not None:
        _generate_async(db, conv_id, day, deepseek, api_key)
    return {"yuxia": _fallback("yuxia"), "qingmei": _fallback("qingmei")}


def blocks_for(db, conv_id, minutes, who="yuxia", deepseek=None, api_key=None):
    data = ensure_day(db, conv_id, minutes, deepseek, api_key)
    return data.get(who) or _fallback(who)


def block_at(db, conv_id, minutes, who="yuxia", deepseek=None, api_key=None):
    """这一刻她/他在做什么"""
    m = int(minutes) % (24 * 60)
    for b in blocks_for(db, conv_id, minutes, who, deepseek, api_key):
        if b["start"] <= m < b["end"]:
            return b
    return {"activity": "空着", "location": "", "reply": "free",
            "enterable": True, "tag": "other", "start": 0, "end": 0}


def cached_block_at(db, conv_id, minutes, who="yuxia"):
    """只看**已经生成并落库**的当天日程；没有缓存就返回 None。

    日程轨道同步（life_tick）用它：兜底模板只作聊天背景，不拿来搬人——
    否则模型还没排好班，她就被一份假课表搬来搬去。
    """
    day = day_of(minutes)
    try:
        cached = db.get_day_schedule(conv_id, day)
    except Exception:
        return None
    if not cached:
        return None
    try:
        data = json.loads(cached)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    m = int(minutes) % (24 * 60)
    for b in (data.get(who) or []):
        if not isinstance(b, dict):
            continue
        try:
            if int(b.get("start", -1)) <= m < int(b.get("end", -1)):
                return b
        except Exception:
            continue
    return None


def blocks_between(db, conv_id, from_minutes, to_minutes, who="yuxia",
                   limit=6, deepseek=None, api_key=None):
    """这段时间里已经结束的日程段（离线结算用）"""
    out = []
    if to_minutes <= from_minutes:
        return out
    day = day_of(from_minutes)
    while day * 1440 < int(to_minutes):
        data = ensure_day(db, conv_id, day * 1440, deepseek, api_key)
        for block in (data.get(who) or []):
            s = day * 1440 + block["start"]
            e = day * 1440 + block["end"]
            if e <= from_minutes or s >= to_minutes:
                continue
            if e > to_minutes:
                continue
            out.append(dict(block, start=s, end=e))
        day += 1
    return out[-limit:]


def describe(db, conv_id, minutes, who="yuxia", deepseek=None, api_key=None,
             actual_location=None):
    """给提示词的一句话：她此刻在做什么。

    日程是「原本的安排」，不是铁律：如果她此刻实际在别处（陪青梅、翘了、
    提前回来），要明确告诉她以眼前为准，别让「在上课」和「在卧室」打架。
    """
    b = block_at(db, conv_id, minutes, who, deepseek, api_key)
    if not b["activity"]:
        return ""
    suffix = {"asleep": "（睡着了）", "busy": "（忙，回消息会短、会慢）", "free": ""}
    line = (f"【此刻的日程】{b['activity']}"
            + (f"，在{b['location']}" if b["location"] else "")
            + suffix.get(b["reply"], ""))
    if actual_location and b["location"] and actual_location != b["location"]:
        line += (f"（这是今天的原安排；你此刻其实在{actual_location}，"
                 "以眼前实际为准，可能是陪青梅、提前回来或翘了）")
    return line


def day_plan(db, conv_id, minutes, who="yuxia", limit=2, deepseek=None, api_key=None):
    """给提示词的一小段「今天接下来」：她后面一两档原本要做什么。

    以前主提示只念「此刻的日程」，她不知道接下来还有课/约/要赶的报告，
    也就不会说「我等下得去图书馆」「晚上还要写作业」——像没有自己的明天。
    当前这一档由 describe() 负责，这里只列之后的安排。
    """
    blocks = blocks_for(db, conv_id, minutes, who, deepseek, api_key)
    if not blocks:
        return ""
    m = int(minutes) % (24 * 60)
    base = int(minutes) - m
    pending = []
    for b in blocks:
        try:
            s, e = int(b["start"]), int(b["end"])
        except Exception:
            continue
        if e <= m or s <= m < e:      # 已经过去 / 就是现在这一档：不重复
            continue
        pending.append((base + s, base + e, b))
    if not pending:
        return ""
    lines = ["【今天接下来】（原本的安排；不合适的话她也可以自己改主意）"]
    for s, e, b in pending[:max(1, int(limit))]:
        act = (b.get("activity") or "").strip()
        loc = (b.get("location") or "").strip()
        if not act and not loc:
            continue
        lines.append(f"- {clock.format_time(s)[-5:]}–{clock.format_time(e)[-5:]}："
                     f"{act}" + (f"（{loc}）" if loc else ""))
    return "\n".join(lines) if len(lines) > 1 else ""


def player_may_enter(db, conv_id, location, minutes, deepseek=None, api_key=None):
    """玩家能不能进这个地方：上课中的教室进不去"""
    b = block_at(db, conv_id, minutes, "yuxia", deepseek, api_key)
    if b["tag"] == "class" and b["location"] == location and not b["enterable"]:
        return False, f"{b['activity']}，这时候进不去"
    return True, ""
