"""
历史记录路由：对话列表、详情、删除、新建
"""
import time

from flask import Blueprint, request, jsonify, current_app

import core.clock as clock
import core.locations as locations
from core.auth import require_auth, ensure_conversation_owner, request_api_key
from core.database import ChatDB
from services import life, life_engine, life_merge
from services.time_keeper import init_clock

history_bp = Blueprint("history", __name__)
db = None  # 由外部注入
deepseek = None  # 由外部注入（打开会话时收尾她过完的日子）


@history_bp.route("/api/history", methods=["GET"])
@require_auth
def get_history():
    return jsonify(db.get_conversations(request.user_id))


@history_bp.route("/api/history/<conv_id>", methods=["GET"])
@require_auth
def get_conversation(conv_id):
    denied = ensure_conversation_owner(db, conv_id, request.user_id)
    if denied:
        return denied

    # v19：打开历史不算「人回来了」——否则重开 App 时先 GET 历史就把 gap 清零，
    # 后面的离线结算永远不会触发。presence 由 /api/chat 与 /api/idle 维护。
    now = init_clock(db, conv_id)
    # v10.0：打开会话时先把到点的日计划兑现；过完的日子写成小结。
    # 服务端一直在运行时后台早已收尾；这里主要照顾「服务端刚启动/刚回来」的情况。
    # TESTING 下只兑现规则，不触发模型调用，保证测试夹具稳定。
    try:
        if not db.is_paused(conv_id):
            testing = bool(current_app.config.get("TESTING"))
            api_key = request_api_key()
            if testing:
                life_engine.advance(db, conv_id, now, deepseek=None, allow_llm=False,
                                    close=False, ensure_schedule=False)
            else:
                can_llm = bool(api_key or getattr(deepseek, "api_key", "")
                               or getattr(deepseek, "_default_api_key", ""))
                life_engine.advance(db, conv_id, now, deepseek=deepseek,
                                    api_key=api_key, allow_llm=can_llm,
                                    ensure_schedule=True)
    except Exception as e:
        print(f"[生活值守] 打开会话时推进跳过: {e}")
    messages = db.get_messages(conv_id)
    atmo = db.get_atmosphere(conv_id, limit=100)
    # v19：近况面板只展示真实发生过的生活事件；旧的故事解读事件不再出现在这里
    events = db.get_life_events(conv_id, limit=50)
    try:
        life_start = db.get_life_start_date(conv_id)
    except Exception:
        life_start = ""
    events = clock.decorate_events(events, life_start)
    location = locations.get_current(db, conv_id)
    player_location = db.get_player_location(conv_id)

    return jsonify({
        "conversation_id": conv_id,
        "messages": messages,
        "phone": db.get_phone_messages(conv_id),
        "unread": db.get_phone_unread(conv_id),
        "atmosphere": [a["content"] for a in atmo],
        "location": location,
        "player_location": player_location,
        "co_located": player_location == location,
        "events": events,
        "life_notes": life.notes_payload(db, conv_id),
        "story_time": clock.format_time(now),
        "wall_time": clock.format_wall_time(now, life_start),
        "life_start_date": life_start,
        "story_minutes": now,
        "sync_at": time.time(),
        "story_summary": events[-1]["description"] if events else "",
        "events_initialized": db.is_events_initialized(conv_id),
    })


@history_bp.route("/api/history/<conv_id>", methods=["DELETE"])
@require_auth
def delete_conversation(conv_id):
    denied = ensure_conversation_owner(db, conv_id, request.user_id)
    if denied:
        return denied
    db.delete_conversation(conv_id)
    return jsonify({"success": True})


MAX_BULK_DELETE = 200


@history_bp.route("/api/history/delete", methods=["POST"])
@require_auth
def delete_conversations():
    """批量删除会话：只删自己的，别人的跳过并报数"""
    data = request.get_json(silent=True) or {}
    ids = data.get("ids") or []
    if not isinstance(ids, list) or not ids:
        return jsonify({"error": "没有要删除的会话"}), 400
    ids = [str(i) for i in ids if str(i).strip()][:MAX_BULK_DELETE]

    deleted, skipped = [], []
    for conv_id in ids:
        if ensure_conversation_owner(db, conv_id, request.user_id):
            skipped.append(conv_id)       # 不是自己的 / 不存在
            continue
        db.delete_conversation(conv_id)
        deleted.append(conv_id)
    return jsonify({"success": True, "deleted": len(deleted),
                    "deleted_ids": deleted, "skipped": len(skipped)})


MAX_MERGE_SOURCES = 100


@history_bp.route("/api/history/merge", methods=["POST"])
@require_auth
def merge_history():
    """把选中的旧会话合并进当前这段生活（v9.0：单一时间线）。

    默认 source_ids 不传 = 把该用户除目标外的所有会话都合并进来；
    默认 delete_sources=true（合并后旧会话删除）；传 false 只复制不删。
    返回合并后的统计与新的 max_message_id（客户端可据此重置通知游标）。
    """
    data = request.get_json(silent=True) or {}
    target_id = str(data.get("target_id") or "").strip()
    if not target_id:
        return jsonify({"error": "缺少 target_id"}), 400
    denied = ensure_conversation_owner(db, target_id, request.user_id)
    if denied:
        return denied
    raw_sources = data.get("source_ids")
    if raw_sources is None:
        raw_sources = [c["id"] for c in db.get_conversations(request.user_id)
                       if c["id"] != target_id]
    if not isinstance(raw_sources, list):
        return jsonify({"error": "source_ids 必须是数组"}), 400
    source_ids = []
    for sid in raw_sources:
        sid = str(sid or "").strip()
        if sid and sid != target_id and sid not in source_ids:
            source_ids.append(sid)
        if len(source_ids) >= MAX_MERGE_SOURCES:
            break
    if not source_ids:
        return jsonify({"error": "没有可合并的旧会话"}), 400
    for sid in source_ids:
        denied = ensure_conversation_owner(db, sid, request.user_id)
        if denied:
            return jsonify({"error": "有旧会话不存在或无权访问"}), 404
    delete_sources = bool(data.get("delete_sources", True))
    try:
        result = life_merge.merge(db, target_id, source_ids,
                                  delete_sources=delete_sources,
                                  user_id=request.user_id)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        print(f"[合并生活] 失败: {e}")
        return jsonify({"error": "合并失败，请稍后再试"}), 500
    return jsonify({"success": True, **result})


@history_bp.route("/api/history/new", methods=["POST"])
@require_auth
def new_conversation():
    """开一个新窗口，生活继续。

    v19：新会话默认继承上一段生活的世界（家、东西、人、生活记忆、近况、时钟、接触），
    只把聊天记录翻到新的一页。想彻底重来，显式传 {"fresh": true}。
    以前的「新对话」等于换一个平行世界：说好的事、妈妈、房间全没了。
    """
    data = request.get_json(silent=True) or {}
    fresh = bool(data.get("fresh"))
    source = ""
    if not fresh:
        # 从当前正在看的这段生活继续（老会话也能被选作「这一段」）；没指定就用最近的
        requested = str(data.get("from_conversation_id") or "").strip()
        try:
            if requested and db.conversation_belongs_to(requested, request.user_id):
                source = requested
            else:
                source = db.get_life_source(request.user_id)
        except Exception as e:
            print(f"[生活] 查找上一段生活失败: {e}")
    conv = db.create_conversation(request.user_id)
    if source:
        try:
            now = init_clock(db, source)
            db.inherit_life(source, conv, now_minutes=now)
        except Exception as e:
            print(f"[生活] 继承失败: {e}")
            source = ""
    return jsonify({"id": conv, "continued_from": source, "fresh": fresh})
