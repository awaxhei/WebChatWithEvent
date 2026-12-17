# -*- coding: utf-8 -*-
"""生活值守（v10.0）：让她的一天在玩家不在时也真的发生。

9.0 的后台 tick 只照顾「刚离开 45 分钟」的会话；页面关久了生活就停，
回来时再由离线结算一次补写。这里的做法是把「她自己的日子」放进数据库：

1. **日计划事项**：排当天日程时一起排出 0–2 件今天会发生的具体小事（day_items）；
2. **兑现**：到点把事项变成一条真实时间戳的 tier=self 事件，并落下后果
   （东西、状态、做完的事、新留下的约定）；重复执行不会重复发生；
3. **日终小结**：一天结束后，从当天日程、已发生的事和对话里写一两句「日子」，
   存进 life_notes(kind='day')，之后进入她的记忆与界面；
4. **缺席补写**：服务端确实没运行的几天，回来时一次补写，按那一天的日程时间
   挂到对应日子，不冒充实时；
5. **值守**：由 server_tick 按数天窗口照看最近的生活；客户端在时仍由 /api/idle
   和 /api/chat 顺带推进，避免两边同时动同一段生活。

原则：规则能推进的就不调模型；模型只用于排当天、日终小结、缺席补写和主动说话。
"""

import json
import re
from datetime import date, datetime, timedelta

import core.clock as clock
import core.locations as locations
import core.runtime as runtime
from config import (
    LIFE_ENGINE_ENABLED, LIFE_DAYS_SHOW, LIFE_DAYS_KEEP, LIFE_DAY_LOOKBACK_DAYS,
    LIFE_BACKFILL_MAX_DAYS, LIFE_ITEMS_MAX, LIFE_STATE_EFFECT_MAX_AGE_MINUTES,
    LIFE_DAY_SUMMARY_MAX_TOKENS, LIFE_BACKFILL_MAX_TOKENS,
    LIFE_DAY_PROMPT, LIFE_BACKFILL_PROMPT,
    LIFE_NOTES_MAX_THREADS,
)
import services.entities as entities
import services.life as life
import services.schedule as schedule
import services.state_engine as state_engine

_ITEM_STALE_DAYS = 7          # 超过这么多天还没兑现的事项不再补演
_EFFECT_STATE_BLOCK = ("睡眠", "清醒")


def _parse_json(raw):
    """容忍代码块围栏与前后多余文字，取一个 JSON 对象。"""
    if not raw or str(raw).startswith("[生成失败"):
        return None
    text = str(raw).strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I).strip()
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


def _start_date(raw):
    try:
        return date.fromisoformat((raw or "")[:10])
    except Exception:
        return date.today()


def _date_label(day, start):
    d = start + timedelta(days=int(day))
    return f"{d.month}月{d.day}日 周{'一二三四五六日'[d.weekday()]}"


def _clean_text(text, limit=160):
    t = str(text or "").strip().strip('"“”「」『』 ')
    t = re.sub(r"\s+", " ", t)
    return t[:limit].rstrip("，、,；; ")


def _msg_day(row):
    try:
        return int(row.get("story_minutes") or 0) // 1440
    except Exception:
        return -1


def _event_day(row):
    sm = clock.parse_display_time(row.get("story_time") or "")
    return None if sm is None else sm // 1440


# ──────────────────────────────────────────────────────────
# 日计划：同步、兑现、后果
# ──────────────────────────────────────────────────────────

def sync_items(db, conv_id, now_minutes, deepseek=None, api_key=None,
               allow_generate=True):
    """确保今天的日程与日计划事项已落库；返回同步进 day_items 的条数。"""
    day = int(now_minutes) // 1440
    # 当天没日程就排一份（异步）；模型不可用时只使用已有缓存，不空转
    if deepseek is not None and allow_generate:
        try:
            schedule.ensure_day(db, conv_id, now_minutes, deepseek, api_key)
        except Exception:
            pass
    total = 0
    for d in (day, day - 1):
        if d < 0:
            continue
        try:
            total += schedule.sync_day_items(db, conv_id, d)
        except Exception:
            pass
    return total


def _resolve_prop_location(db, conv_id, item, prop):
    """事项后果里的东西放在哪：优先已有的地点，否则跟事项/她此刻的位置走。"""
    try:
        known = set(locations.list_names(db, conv_id))
    except Exception:
        known = set()
    try:
        current = db.get_current_location(conv_id) or ""
    except Exception:
        current = ""
    candidates = [prop.get("在哪"), item.get("location"), current]
    for loc in candidates:
        loc = (loc or "").strip()
        if loc and (not known or loc in known):
            return loc
    return (current or item.get("location") or "").strip()


def _apply_effect(db, conv_id, item, effect, now_minutes):
    """落实一件小事留下的后果；返回做了什么（调试/测试用）。"""
    done = []
    if not isinstance(effect, dict):
        return done
    # 1) 东西：新增或改变状态，并留下待处理后果
    prop = effect.get("道具")
    if isinstance(prop, dict):
        name = str(prop.get("名字") or "").strip()[:16]
        loc = _resolve_prop_location(db, conv_id, item, prop)
        if name and loc:
            entry = {"名字": name}
            state = str(prop.get("状态") or "").strip()[:40]
            if state:
                entry["状态"] = state
            if "后果" in prop:
                entry["后果"] = str(prop.get("后果") or "").strip()[:60]
            try:
                saved = entities.remember_props(db, conv_id, loc, [entry])
                if saved:
                    done.append({"kind": "prop", "name": name, "location": loc})
            except Exception as e:
                print(f"[生活值守] 物件后果落库失败: {e}")
    # 2) 状态：只在刚发生不久时生效，不拿旧事覆盖此刻
    state = state_engine.normalize(effect.get("状态"))
    if state and state not in _EFFECT_STATE_BLOCK:
        try:
            age = int(now_minutes) - int(item.get("at_minutes") or 0)
        except Exception:
            age = 0
        if 0 <= age <= int(LIFE_STATE_EFFECT_MAX_AGE_MINUTES):
            state_engine.set_state(db, conv_id, state, now_minutes)
            done.append({"kind": "state", "value": state})
    # 3) 完成：把因此做完的「说好的/还没做完」关掉
    finish = str(effect.get("完成") or "").strip()
    if finish:
        try:
            for n in db.get_life_notes(conv_id, kind="thread", status="open",
                                       limit=LIFE_NOTES_MAX_THREADS):
                if life._similar(finish, n.get("text") or ""):
                    db.update_life_note(n["id"], status="done")
                    done.append({"kind": "done", "text": n.get("text") or ""})
                    break
        except Exception:
            pass
    # 4) 新约定：这件事又留下什么还没做完的
    new_thread = str(effect.get("新约定") or "").strip()[:60]
    if new_thread:
        try:
            open_now = db.get_life_notes(conv_id, kind="thread", status="open",
                                         limit=LIFE_NOTES_MAX_THREADS)
            if not any(life._similar(new_thread, n.get("text") or "") for n in open_now) \
                    and len(open_now) < int(LIFE_NOTES_MAX_THREADS):
                db.add_life_note(conv_id, "thread", new_thread, status="open",
                                 importance=7,
                                 story_minutes=int(item.get("at_minutes") or now_minutes))
                done.append({"kind": "thread", "text": new_thread})
        except Exception:
            pass
    return done


def actualize(db, conv_id, now_minutes):
    """把到点的日计划事项兑现成真实时间戳的事件；幂等，可重复调用。"""
    now_minutes = int(now_minutes)
    try:
        pending = db.get_pending_day_items(conv_id, now_minutes, limit=50)
    except Exception:
        return []
    out = []
    for item in pending:
        at = int(item.get("at_minutes") or 0)
        if at < now_minutes - _ITEM_STALE_DAYS * 1440:
            try:
                db.mark_day_item(item["id"], "skipped", 0)
            except Exception:
                pass
            continue
        try:
            effect = json.loads(item.get("effect") or "{}")
        except Exception:
            effect = {}
        if not isinstance(effect, dict):
            effect = {}
        title = (item.get("title") or "").strip()[:24] or "一件小事"
        desc = (item.get("description") or "").strip()[:160]
        event_id = 0
        try:
            event_id = db.add_event(
                conv_id, "misc", title, desc or title, "completed",
                story_time=clock.format_time(at), tier="self") or 0
        except Exception as e:
            print(f"[生活值守] 事件落库失败: {e}")
        effects = []
        try:
            effects = _apply_effect(db, conv_id, item, effect, now_minutes)
        except Exception as e:
            print(f"[生活值守] 后果处理失败: {e}")
        try:
            db.mark_day_item(item["id"], "done", event_id)
        except Exception:
            pass
        out.append({
            "id": item["id"], "event_id": event_id, "title": title,
            "at_minutes": at, "story_time": clock.format_time(at),
            "effects": effects,
        })
    return out


# ──────────────────────────────────────────────────────────
# 日终小结：把一天写成有时效的「日子」
# ──────────────────────────────────────────────────────────

def _day_records(db, conv_id, day):
    """某一天已经有的记录：日程、事项、事件、消息。"""
    blocks = []
    try:
        payload = json.loads(db.get_day_schedule(conv_id, day) or "{}")
        if isinstance(payload, dict):
            blocks = payload.get("yuxia") or []
    except Exception:
        blocks = []
    try:
        items = db.get_day_items(conv_id, day=day)
    except Exception:
        items = []
    events = []
    try:
        for e in db.get_life_events(conv_id, limit=500):
            if _event_day(e) == int(day):
                events.append(e)
    except Exception:
        events = []
    msgs = []
    try:
        for m in db.get_messages(conv_id):
            if _msg_day(m) == int(day) and (m.get("channel") or "chat") in (
                    "chat", "phone", "action"):
                msgs.append(m)
    except Exception:
        msgs = []
    return {"blocks": blocks, "items": items, "events": events, "messages": msgs,
            "has": bool(blocks or items or events or msgs)}


def _build_day_facts(db, conv_id, day, start):
    rec = _day_records(db, conv_id, day)
    lines = [f"【日期】{start + timedelta(days=day)}（周{'一二三四五六日'[(start + timedelta(days=day)).weekday()]}）；故事日序号 {day}"]
    if rec["blocks"]:
        lines.append("【她这一天的日程】")
        for b in rec["blocks"]:
            try:
                s, e = int(b.get("start", 0)), int(b.get("end", 0))
            except Exception:
                continue
            act = (b.get("activity") or "").strip()
            loc = (b.get("location") or "").strip()
            if (b.get("reply") or "") == "asleep":
                continue
            lines.append(f"- {s // 60:02d}:{s % 60:02d}–{e // 60:02d}:{e % 60:02d}："
                         f"{act}" + (f"（{loc}）" if loc else ""))
    if rec["events"]:
        lines.append("【已经发生的事】")
        for e in rec["events"][-8:]:
            sm = clock.parse_display_time(e.get("story_time") or "")
            when = ""
            if sm is not None:
                when = f"{sm % 1440 // 60:02d}:{sm % 60:02d}｜"
            desc = (e.get("description") or "").strip()
            title = (e.get("title") or "").strip()
            body = f"{title}：{desc}" if desc and desc != title else title
            lines.append(f"- {when}{body}")
    if rec["messages"]:
        lines.append("【你们这一天的对话（节选）】")
        for m in rec["messages"][-10:]:
            who = "青梅" if m.get("role") == "user" else "尤夏"
            text = life._readable(m)
            if text:
                lines.append(f"- {who}：{text[:60]}")
    try:
        notes = life.notes_payload(db, conv_id)
        if notes.get("self"):
            lines.append("【她自己的事】")
            lines += [f"- {x}" for x in notes["self"][:5]]
        open_threads = [t["text"] for t in notes.get("threads") or []
                        if t.get("status") != "done"]
        if open_threads:
            lines.append("【还没做完/说好的】")
            lines += [f"- {x}" for x in open_threads[:5]]
        if notes.get("days"):
            lines.append("【前几天的日子】")
            lines += [f"- {x}" for x in notes["days"][:2]]
    except Exception:
        pass
    return "\n".join(lines), rec


def _fallback_summary(rec):
    """模型不可用时，用日程与已发生的事拼一句老实话。"""
    parts = []
    for b in rec.get("blocks") or []:
        if (b.get("reply") or "") == "asleep":
            continue
        act = (b.get("activity") or "").strip()
        if not act:
            continue
        if not parts or parts[-1] != act:
            parts.append(act)
    ev_titles = []
    for e in (rec.get("events") or [])[-3:]:
        t = (e.get("title") or "").strip()
        if t and t not in parts and t not in ev_titles:
            ev_titles.append(t)
    out = ""
    if parts:
        out = "；".join(parts[:6])
    if ev_titles:
        out = (out + "；" if out else "") + "还做了：" + "、".join(ev_titles[:2])
    if rec.get("messages") and not out:
        out = "和青梅说了几句话"
    elif rec.get("messages"):
        out += "；和青梅说了几句话"
    out = out.strip("；")
    if not out:
        return ""
    return _clean_text(out + "。", 140)


def _fallback_missing(day, start):
    d = start + timedelta(days=int(day))
    if d.weekday() >= 5:
        return "周末在公寓休息、收拾屋子，偶尔出门买东西；没什么特别的事。"
    return "照常上课、吃饭、回公寓，没发生什么特别的事。"


def _backfill_facts(db, conv_id, missing_days, start):
    lines = ["【要补写的日子】（没有日程也没有记录；玩家不在，服务端也没运行）"]
    for day in missing_days:
        d = start + timedelta(days=int(day))
        lines.append(f"- 故事日序号 {day}：{d.isoformat()}（周{'一二三四五六日'[d.weekday()]}）")
    try:
        notes = life.notes_payload(db, conv_id)
        if notes.get("self") or notes.get("facts") or notes.get("threads"):
            lines.append("【她的生活记忆】")
            lines += [f"- 她自己：{x}" for x in (notes.get("self") or [])[:5]]
            lines += [f"- 青梅：{x}" for x in (notes.get("facts") or [])[:4]]
            lines += [f"- 还没做完：{t['text']}" for t in (notes.get("threads") or [])
                      if t.get("status") != "done"][:4]
        if notes.get("days"):
            lines.append("【最近的日子】")
            lines += [f"- {x}" for x in notes["days"][:2]]
    except Exception:
        pass
    try:
        rows = [m for m in db.get_messages(conv_id)
                if (m.get("channel") or "chat") in ("chat", "phone")][-8:]
        if rows:
            lines.append("【你们最后说的话】")
            for m in rows:
                who = "青梅" if m.get("role") == "user" else "尤夏"
                lines.append(f"- {who}：{life._readable(m)[:60]}")
    except Exception:
        pass
    lines.append("请按上面的故事日序号逐日补写；只输出 JSON。")
    return "\n".join(lines)


def _parse_backfill_days(data, missing_days, start):
    """把补写结果按故事日序号/日期对齐到缺失的日子。"""
    out = {}
    if not isinstance(data, dict):
        return out
    for item in data.get("days") or []:
        if not isinstance(item, dict):
            continue
        day = None
        raw_day = item.get("day")
        if raw_day is not None:
            try:
                day = int(str(raw_day).strip())
            except Exception:
                day = None
        if day is None and item.get("date"):
            try:
                day = (date.fromisoformat(str(item["date"])[:10]) - start).days
            except Exception:
                day = None
        if day is None or day not in missing_days:
            continue
        summary = _clean_text(item.get("summary") or item.get("text") or "", 140)
        events = []
        for ev in (item.get("events") or [])[:1]:
            if not isinstance(ev, dict):
                continue
            title = str(ev.get("title") or "").strip()[:24]
            if not title:
                continue
            tod = 0
            raw_t = str(ev.get("time") or "").strip()
            try:
                if ":" in raw_t or "：" in raw_t:
                    h, mm = re.split(r"[:：]", raw_t, maxsplit=1)[:2]
                    tod = max(0, min(1439, int(h) * 60 + int(mm)))
                elif raw_t:
                    tod = max(0, min(1439, int(raw_t)))
            except Exception:
                tod = 0
            events.append({
                "at_minutes": int(day) * 1440 + tod,
                "title": title,
                "description": str(ev.get("description") or "").strip()[:160],
            })
        out[int(day)] = {"summary": summary, "events": events}
    return out


def close_days(db, conv_id, now_minutes, deepseek=None, api_key=None,
               allow_llm=True, limit=2, now_ts=None):
    """收尾已经过完的日子：有记录的写日终小结；完全没记录的补写。

    - 只回看最近 LIFE_DAY_LOOKBACK_DAYS 天，避免升级后一次补很多；
    - 需要模型时最多为 limit 个有记录的日子各调一次；缺记录的日子合并成一次补写；
    - 模型失败时退回日程拼出的老实话，不留下空档。
    """
    stats = {"days": 0, "backfilled": 0, "events": 0, "calls": 0}
    now_minutes = int(now_minutes)
    now_day = now_minutes // 1440
    try:
        start = _start_date(db.get_life_start_date(conv_id))
    except Exception:
        start = date.today()
    try:
        existing = {int(n.get("story_minutes") or 0) // 1440
                    for n in db.get_day_notes(conv_id, limit=60)}
    except Exception:
        existing = set()
    look = max(1, int(LIFE_DAY_LOOKBACK_DAYS))
    first = max(0, now_day - look)
    # 玩家最后一次出现的那天：只有在那之后（含当天）完全空白的日子才值得补写，
    # 避免给从未用过的新会话/很早以前的日子凭空造回忆。
    last_seen_day = None
    try:
        last_seen = float(db.get_last_seen_at(conv_id) or 0)
    except Exception:
        last_seen = 0.0
    if last_seen > 0:
        try:
            last_seen_day = (datetime.fromtimestamp(last_seen).date() - start).days
        except Exception:
            last_seen_day = None

    covered, missing = [], []
    for day in range(first, now_day):
        if day in existing:
            continue
        rec = _day_records(db, conv_id, day)
        if rec["has"]:
            covered.append((day, rec))
        elif last_seen_day is not None and day >= last_seen_day:
            missing.append(day)

    # 1) 有记录的日子：各写一条日终小结（最多 limit 次模型调用，其余下次再收）
    for day, rec in covered[:max(0, int(limit))]:
        summary = ""
        if allow_llm and deepseek is not None:
            try:
                raw = deepseek.chat_sync(
                    [{"role": "user", "content": _build_day_facts(db, conv_id, day, start)[0]}],
                    system_prompt=LIFE_DAY_PROMPT,
                    temperature=0.4,
                    api_key_override=api_key or None,
                    max_tokens=LIFE_DAY_SUMMARY_MAX_TOKENS,
                    thinking=False,
                )
                stats["calls"] += 1
                data = _parse_json(raw)
                if data:
                    summary = _clean_text(data.get("summary") or "", 140)
            except Exception as e:
                print(f"[生活值守] 日终小结失败: {e}")
        if not summary:
            summary = _fallback_summary(rec)
        if not summary:
            continue
        try:
            db.upsert_day_note(conv_id, day, summary, keep=LIFE_DAYS_KEEP)
            existing.add(day)
            stats["days"] += 1
        except Exception as e:
            print(f"[生活值守] 日终小结落库失败: {e}")

    # 2) 完全没有记录的日子：一次补写，按真实日期挂到对应日子
    if missing and int(LIFE_BACKFILL_MAX_DAYS) > 0:
        missing = missing[-int(LIFE_BACKFILL_MAX_DAYS):]
        parsed = {}
        if allow_llm and deepseek is not None:
            try:
                raw = deepseek.chat_sync(
                    [{"role": "user", "content": _backfill_facts(db, conv_id, missing, start)}],
                    system_prompt=LIFE_BACKFILL_PROMPT,
                    temperature=0.6,
                    api_key_override=api_key or None,
                    max_tokens=LIFE_BACKFILL_MAX_TOKENS,
                    thinking=False,
                )
                stats["calls"] += 1
                parsed = _parse_backfill_days(_parse_json(raw), missing, start)
            except Exception as e:
                print(f"[生活值守] 缺席补写失败: {e}")
        for day in missing:
            if day in existing:
                continue
            info = parsed.get(day) or {}
            summary = info.get("summary") or _fallback_missing(day, start)
            try:
                db.upsert_day_note(conv_id, day, summary, keep=LIFE_DAYS_KEEP)
                existing.add(day)
                stats["days"] += 1
                stats["backfilled"] += 1
            except Exception as e:
                print(f"[生活值守] 补写落库失败: {e}")
                continue
            for ev in (info.get("events") or [])[:1]:
                try:
                    db.add_event(
                        conv_id, "misc", ev["title"], ev.get("description") or ev["title"],
                        "completed", story_time=clock.format_time(ev["at_minutes"]),
                        tier="self")
                    stats["events"] += 1
                except Exception:
                    pass
    return stats


# ──────────────────────────────────────────────────────────
# 入口：一次推进
# ──────────────────────────────────────────────────────────

def advance(db, conv_id, now_minutes, deepseek=None, api_key=None,
            allow_llm=True, close=True, ensure_schedule=True):
    """推进一段生活：同步日计划 → 兑现到点事项 → 收尾过完的日子。

    规则能推进的部分不依赖 Key；模型调用集中在排当天、日终与缺席补写。
    返回统计（items/events/days/backfilled/summary_calls），测试与调试用。
    """
    stats = {"items": 0, "events": 0, "days": 0, "backfilled": 0,
             "summary_calls": 0}
    if not LIFE_ENGINE_ENABLED:
        return stats
    # 同一段生活同一时刻只让一个路径推进：后台 tick 与 /api/idle、打开会话、
    # 回话前兑现可能同时发生；锁是 RLock，tick 外层已持有时可以重入。
    lock = runtime.lock_for(conv_id)
    if not lock.acquire(blocking=False):
        return stats
    try:
        now_minutes = int(now_minutes)
        ds = deepseek if allow_llm else None
        # 已缓存的日程随时同步出日计划；只有在允许「替她排出新的一天」时才触发排班
        sync_items(db, conv_id, now_minutes,
                   deepseek=(ds if ensure_schedule else None), api_key=api_key,
                   allow_generate=bool(ds and ensure_schedule))
        done = actualize(db, conv_id, now_minutes)
        stats["items"] = len(done)
        stats["events"] = len(done)
        if close:
            cstats = close_days(db, conv_id, now_minutes, deepseek=ds,
                                api_key=api_key,
                                allow_llm=bool(allow_llm and ds is not None))
            stats["days"] = cstats.get("days", 0)
            stats["backfilled"] = cstats.get("backfilled", 0)
            stats["summary_calls"] = cstats.get("calls", 0)
        return stats
    finally:
        lock.release()


__all__ = [
    "sync_items", "actualize", "close_days", "advance",
]
