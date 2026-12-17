# -*- coding: utf-8 -*-
"""把旧会话合并成一条时间线（v9.0）

以前每个「新会话」都是一段独立生活：家、东西、人、记忆继承过去了，但旧聊天记录留在旧窗口，
想翻旧事就得在 25 个会话之间来回切。这里把选中的旧会话真正并进当前这段生活：

- 以最早的 `life_start_date` 为这段生活的起点；当前生活的已有消息/事件/记忆整体后移
  （真实日期保持不变），旧会话的消息/事件按各自起点换算到同一条时间线上；
- 消息与事件按时间重排重建（因此历史、上下文、近况顺序都是对的）；
- 地点、物件、人物（含后果备注）、生活记忆（去重、封顶）并进来；
- 当前日程表按天数平移，日程同步 key 清空，下一次会按新时间线重新对齐；
- 旧的会话默认删除（真正只剩一条时间线），也可以传 delete_sources=false 只复制不删。

时间一律以 `life_start_date + story_minutes` 为准；旧消息没有 story_minutes 时退回 `created_at`。
"""
import time
from datetime import date, datetime, timedelta

import core.clock as clock
import services.life as life
from config import (
    LIFE_NOTES_MAX_FACTS, LIFE_NOTES_MAX_SELF, LIFE_NOTES_MAX_THREADS,
    LIFE_NOTES_MAX_MOMENTS, LIFE_NOTES_MAX_TENSIONS, LIFE_DAYS_KEEP,
)

_MAX_SOURCE = 100


def _parse_created(text):
    raw = (text or "").strip()
    for fmt, n in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%dT%H:%M:%S", 19),
                   ("%Y-%m-%d %H:%M", 16), ("%Y-%m-%d", 10)):
        try:
            return datetime.strptime(raw[:n], fmt)
        except Exception:
            continue
    return None


def _start_of(row):
    raw = (row.get("life_start_date") or row.get("created_at") or "")[:10]
    try:
        return date.fromisoformat(raw)
    except Exception:
        return date.today()


def _map_time(story_minutes, created_at, start, earliest):
    """旧会话里的一刻 → 合并后时间线（从 earliest 起算的分钟），保证非负"""
    try:
        sm = int(story_minutes or 0)
    except Exception:
        sm = 0
    if sm > 0:
        d = start + timedelta(days=sm // 1440)
        tod = sm % 1440
    else:
        dt = _parse_created(created_at)
        if dt is not None:
            d, tod = dt.date(), dt.hour * 60 + dt.minute
        else:
            d, tod = start, 0
    return max(0, (d - earliest).days * 1440 + tod)


def _map_event_story(story_time, created_at, start, earliest):
    sm = clock.parse_display_time(story_time or "")
    if sm is not None:
        d = start + timedelta(days=sm // 1440)
        tod = sm % 1440
        return max(0, (d - earliest).days * 1440 + tod)
    return _map_time(0, created_at, start, earliest)


def merge(db, target_id, source_ids, delete_sources=True, user_id=None):
    """把 source_ids 合并进 target_id；返回统计。失败抛 ValueError/异常（事务回滚）。"""
    target = db.get_conversation_row(target_id)
    if not target:
        raise ValueError("目标会话不存在")
    if user_id is not None and int(target.get("user_id") or 0) != int(user_id):
        raise ValueError("无权合并这段会话")

    seen_src = set()
    sources = []
    for sid in source_ids or []:
        sid = str(sid or "").strip()
        if not sid or sid == target_id or sid in seen_src:
            continue
        row = db.get_conversation_row(sid)
        if not row:
            continue
        if user_id is not None and int(row.get("user_id") or 0) != int(user_id):
            raise ValueError("无权合并选中的旧会话")
        seen_src.add(sid)
        sources.append(row)
        if len(sources) >= _MAX_SOURCE:
            break
    if not sources:
        raise ValueError("没有可合并的旧会话")

    target_start = _start_of(target)
    src_starts = {s["id"]: _start_of(s) for s in sources}
    earliest = min([target_start] + list(src_starts.values()))
    delta_days = (target_start - earliest).days
    shift = delta_days * 1440

    # ── 读现有数据 ──
    t_msgs = db.get_messages(target_id)
    t_events = db.get_events(target_id, limit=100000)
    t_notes = db.get_life_notes(target_id, limit=1000)
    t_locs = set(db.get_location_names(target_id))
    t_props = db.get_all_props(target_id, limit=500)
    t_npc_names = {n["name"] for n in db.get_npcs(target_id, status="active")}
    t_gone_names = {n["name"] for n in db.get_npcs(target_id, status="gone")}
    t_prop_keys = {(p.get("location") or "", p["name"]) for p in t_props}

    # ── 消息：当前生活的后移，旧会话各自换算 ──
    merged_msgs = []
    for i, m in enumerate(t_msgs):
        new_sm = _map_time(m.get("story_minutes"), m.get("created_at"), target_start, earliest)
        if int(m.get("story_minutes") or 0) > 0:
            new_sm = max(0, int(m["story_minutes"]) + shift)
        merged_msgs.append({
            "role": m.get("role") or "user",
            "content": m.get("content") or "",
            "channel": m.get("channel") or "chat",
            "scene": m.get("scene") or "",
            "speaker": m.get("speaker") or "",
            "story_minutes": new_sm,
            "created_at": m.get("created_at") or "",
            "_order": (0, i),
        })
    for si, src in enumerate(sources):
        sid = src["id"]
        start = src_starts[sid]
        for i, m in enumerate(db.get_messages(sid)):
            new_sm = _map_time(m.get("story_minutes"), m.get("created_at"), start, earliest)
            merged_msgs.append({
                "role": m.get("role") or "user",
                "content": m.get("content") or "",
                "channel": m.get("channel") or "chat",
                "scene": m.get("scene") or "",
                "speaker": m.get("speaker") or "",
                "story_minutes": new_sm,
                "created_at": m.get("created_at") or "",
                "_order": (1 + si, i),
            })
    merged_msgs.sort(key=lambda m: (m["story_minutes"], m["_order"]))

    # ── 事件：按时间重排；旧的故事解读事件也一并带过来（近况/提示词本来就会过滤） ──
    merged_events = []
    seen_ev = set()
    for i, ev in enumerate(t_events):
        # 注意：_map_event_story 已经按 (target_start → earliest) 换算过，不要再加 shift
        new_sm = _map_event_story(ev.get("story_time"), ev.get("created_at"), target_start, earliest)
        sig = (ev.get("event_type"), ev.get("title"), ev.get("description"), new_sm)
        seen_ev.add(sig)
        merged_events.append({
            "event_type": ev.get("event_type") or "misc",
            "title": ev.get("title") or "",
            "description": ev.get("description") or "",
            "status": ev.get("status") or "active",
            "story_time": clock.format_time(new_sm),
            "tier": ev.get("tier") or "",
            "created_at": ev.get("created_at") or "",
            "_order": (0, i, new_sm),
        })
    for si, src in enumerate(sources):
        sid = src["id"]
        start = src_starts[sid]
        for i, ev in enumerate(db.get_events(sid, limit=100000)):
            new_sm = _map_event_story(ev.get("story_time"), ev.get("created_at"), start, earliest)
            sig = (ev.get("event_type"), ev.get("title"), ev.get("description"), new_sm)
            if sig in seen_ev:
                continue
            seen_ev.add(sig)
            merged_events.append({
                "event_type": ev.get("event_type") or "misc",
                "title": ev.get("title") or "",
                "description": ev.get("description") or "",
                "status": ev.get("status") or "active",
                "story_time": clock.format_time(new_sm),
                "tier": ev.get("tier") or "",
                "created_at": ev.get("created_at") or "",
                "_order": (1 + si, i, new_sm),
            })
    merged_events.sort(key=lambda e: (e["_order"][2], e["_order"][0], e["_order"][1]))

    # ── 日子（kind='day'）：按真实日期合并，同一天以当前生活为准；只留最近若干天 ──
    merged_days = {}

    def _add_day_note(n, start, origin):
        try:
            day = int(n.get("story_minutes") or 0) // 1440
        except Exception:
            day = 0
        d = start + timedelta(days=day)
        new_day = max(0, (d - earliest).days)
        if new_day in merged_days:
            return False
        merged_days[new_day] = {
            "kind": "day",
            "text": n.get("text") or "",
            "status": "open",
            "importance": int(n.get("importance") or 7),
            "story_minutes": new_day * 1440,
            "intensity": 1,
            "created_at": n.get("created_at") or "",
            "updated_at": n.get("updated_at") or "",
            "_origin": origin,
        }
        return True

    for i, n in enumerate(t_notes):
        if (n.get("kind") or "") == "day":
            _add_day_note(n, target_start, (0, i))
    for si, src in enumerate(sources):
        for i, n in enumerate(db.get_life_notes(src["id"], limit=1000)):
            if (n.get("kind") or "") == "day":
                _add_day_note(n, src_starts[src["id"]], (1 + si, i))
    day_notes = sorted(merged_days.values(), key=lambda x: x["story_minutes"])
    if len(day_notes) > int(LIFE_DAYS_KEEP):
        day_notes = day_notes[-int(LIFE_DAYS_KEEP):]

    # ── 生活记忆：当前优先，旧会话去重 + 封顶；已完成的约定/说开的心结不带 ──
    caps = {"fact": LIFE_NOTES_MAX_FACTS, "self": LIFE_NOTES_MAX_SELF,
            "thread": LIFE_NOTES_MAX_THREADS, "moment": LIFE_NOTES_MAX_MOMENTS,
            "tension": LIFE_NOTES_MAX_TENSIONS}
    merged_notes = []
    note_counts = {k: 0 for k in caps}

    def _add_note(n, new_sm, origin):
        kind = n.get("kind") or "fact"
        if kind not in caps:
            return False
        status = n.get("status") or "open"
        if status != "open" and kind in ("thread", "tension"):
            return False
        if any(x["kind"] == kind and life._similar(x["text"], n.get("text") or "")
               for x in merged_notes):
            return False
        if note_counts[kind] >= caps[kind]:
            return False
        try:
            intensity = int(n.get("intensity") or 1)
        except Exception:
            intensity = 1
        merged_notes.append({
            "kind": kind,
            "text": n.get("text") or "",
            "status": status,
            "importance": int(n.get("importance") or 6),
            "story_minutes": new_sm,
            "intensity": max(1, min(3, intensity)),
            "created_at": n.get("created_at") or "",
            "updated_at": n.get("updated_at") or "",
            "_origin": origin,
        })
        note_counts[kind] += 1
        return True

    for i, n in enumerate(t_notes):
        if (n.get("kind") or "") == "day":
            continue
        _add_note(n, _map_time(n.get("story_minutes"), n.get("created_at"),
                               target_start, earliest), (0, i))
    for si, src in enumerate(sources):
        sid = src["id"]
        start = src_starts[sid]
        for i, n in enumerate(db.get_life_notes(sid, limit=1000)):
            if (n.get("kind") or "") == "day":
                continue
            _add_note(n, _map_time(n.get("story_minutes"), n.get("created_at"),
                                   start, earliest), (1 + si, i))
    merged_notes.extend(day_notes)
    merged_notes.sort(key=lambda n: (n["story_minutes"], n["_origin"]))

    # ── 时间线起点/现在 ──
    real_now = datetime.now()
    new_now = max(0, (real_now.date() - earliest).days * 1440 + real_now.hour * 60 + real_now.minute)
    if int(target.get("story_minutes") or 0) > 0:
        new_now = max(new_now, int(target["story_minutes"]) + shift)
    if merged_msgs:
        new_now = max(new_now, merged_msgs[-1]["story_minutes"] + 1)
    new_now = max(0, int(new_now))

    conn = db._get_conn()
    try:
        with conn:
            # 1) 重建消息（按时间线顺序重新分配 id，保证历史/上下文/近况顺序一致）
            conn.execute("DELETE FROM messages WHERE conversation_id=?", (target_id,))
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            for m in merged_msgs:
                conn.execute(
                    "INSERT INTO messages(conversation_id, role, content, channel, scene,"
                    " story_minutes, speaker, created_at) VALUES(?,?,?,?,?,?,?,?)",
                    (target_id, m["role"], m["content"], m["channel"], m["scene"],
                     int(m["story_minutes"]), m["speaker"], m["created_at"] or now_str))
            # 2) 重建事件
            conn.execute("DELETE FROM events WHERE conversation_id=?", (target_id,))
            for ev in merged_events:
                conn.execute(
                    "INSERT INTO events(conversation_id, event_type, title, description,"
                    " status, story_time, tier, created_at) VALUES(?,?,?,?,?,?,?,?)",
                    (target_id, ev["event_type"], ev["title"], ev["description"],
                     ev["status"], ev["story_time"], ev["tier"],
                     ev["created_at"] or now_str))
            # 3) 重建生活记忆（保留强度与时间）
            conn.execute("DELETE FROM life_notes WHERE conversation_id=?", (target_id,))
            for n in merged_notes:
                conn.execute(
                    "INSERT INTO life_notes(conversation_id, kind, text, status, importance,"
                    " story_minutes, intensity, created_at, updated_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?)",
                    (target_id, n["kind"], n["text"], n["status"], n["importance"],
                     int(n["story_minutes"]), n["intensity"],
                     n["created_at"] or now_str, n["updated_at"] or now_str))
            # 4) 地点 / 物件 / 人物（当前已有的优先；旧会话只补缺）
            for src in sources:
                sid = src["id"]
                conn.execute(
                    "INSERT OR IGNORE INTO locations(conversation_id, name, description,"
                    " variants, private, created_at)"
                    " SELECT ?, name, description, variants, private, created_at"
                    " FROM locations WHERE conversation_id=?", (target_id, sid))
                conn.execute(
                    "INSERT OR IGNORE INTO props(conversation_id, location, name, state,"
                    " consequence, updated_at)"
                    " SELECT ?, location, name, state, consequence, updated_at"
                    " FROM props WHERE conversation_id=?", (target_id, sid))
                for p in db.get_npcs(sid, status="active"):
                    if p["name"] in t_npc_names or p["name"] in t_gone_names:
                        continue
                    conn.execute(
                        "INSERT INTO npcs(conversation_id, name, role, location, persona,"
                        " status, created_at, last_spoke_at, phone, declared, source, note)"
                        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (target_id, p["name"], p.get("role") or "", p.get("location") or "",
                         p.get("persona") or "", "active", p.get("created_at") or now_str,
                         p.get("last_spoke_at") or 0, p.get("phone") or 0,
                         p.get("declared") or 0, p.get("source") or "",
                         p.get("note") or ""))
                    t_npc_names.add(p["name"])
            # 5) 当前日程与未兑现的日计划按新起点平移天数；同步 key 清空，下一轮重新对齐
            if delta_days:
                conn.execute("UPDATE day_schedules SET day=day+? WHERE conversation_id=?",
                             (int(delta_days), target_id))
                try:
                    conn.execute(
                        "UPDATE day_items SET day=day+?, at_minutes=at_minutes+?"
                        " WHERE conversation_id=?", (int(delta_days), int(shift), target_id))
                except Exception:
                    pass
            conn.execute(
                "UPDATE conversations SET life_start_date=?, story_minutes=?, story_at=?,"
                " contact_at=CASE WHEN contact_at>0 THEN contact_at+? ELSE contact_at END,"
                " schedule_sync_key='', updated_at=datetime('now','localtime') WHERE id=?",
                (earliest.isoformat(), int(new_now), time.time(), int(shift), target_id))
            # 6) 删掉旧会话（真正只剩一条时间线）
            if delete_sources:
                for src in sources:
                    conn.execute("DELETE FROM conversations WHERE id=?", (src["id"],))
        max_mid = conn.execute(
            "SELECT COALESCE(MAX(id),0) AS m FROM messages WHERE conversation_id=?",
            (target_id,)).fetchone()["m"]
    finally:
        conn.close()

    return {
        "target_id": target_id,
        "merged_sources": [s["id"] for s in sources],
        "deleted_sources": bool(delete_sources),
        "life_start_date": earliest.isoformat(),
        "story_minutes": int(new_now),
        "max_message_id": int(max_mid or 0),
        "messages": len(merged_msgs),
        "events": len(merged_events),
        "life_notes": len(merged_notes),
        "days": len(day_notes),
        "new_messages": sum(1 for m in merged_msgs if m["_order"][0] > 0),
    }
