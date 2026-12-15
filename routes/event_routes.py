"""
事件路由：事件初始化、查询
"""
from flask import Blueprint, request, jsonify

import core.clock as clock
from core.auth import require_auth, ensure_conversation_owner, request_api_key
from core.database import ChatDB
from core.deepseek_client import DeepSeekClient
from services import life
from services.time_keeper import init_clock

event_bp = Blueprint("events", __name__)
db = None       # 由外部注入
deepseek = None # 由外部注入


@event_bp.route("/api/events/init/<conv_id>", methods=["POST"])
@require_auth
def init_events(conv_id):
    """v19：不再让 AI 把历史对话总结成「剧情节点」，只标记已初始化并返回近况。

    前端仍可能对旧会话调用这个接口；保留成功返回，省掉一次没有意义的模型调用。
    """
    denied = ensure_conversation_owner(db, conv_id, request.user_id)
    if denied:
        return denied
    try:
        now = init_clock(db, conv_id)
        db.mark_events_initialized(conv_id)
        events = db.get_life_events(conv_id, limit=50)
        try:
            life_start = db.get_life_start_date(conv_id)
        except Exception:
            life_start = ""
        events = clock.decorate_events(events, life_start)
        return jsonify({
            "success": True,
            "story_time": clock.format_time(now),
            "wall_time": clock.format_wall_time(now, life_start),
            "life_start_date": life_start,
            "story_summary": events[-1]["description"] if events else "",
            "events": events,
            "life_notes": life.notes_payload(db, conv_id),
            "has_push": False,
            "push_hint": "",
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@event_bp.route("/api/events/<conv_id>", methods=["GET"])
@require_auth
def get_events(conv_id):
    denied = ensure_conversation_owner(db, conv_id, request.user_id)
    if denied:
        return denied
    now = init_clock(db, conv_id)
    events = db.get_life_events(conv_id, limit=50)
    try:
        life_start = db.get_life_start_date(conv_id)
    except Exception:
        life_start = ""
    events = clock.decorate_events(events, life_start)
    return jsonify({
        "events": events,
        "life_notes": life.notes_payload(db, conv_id),
        "story_time": clock.format_time(now),
        "wall_time": clock.format_wall_time(now, life_start),
        "life_start_date": life_start,
        "initialized": db.is_events_initialized(conv_id),
        "location": db.get_current_location(conv_id),
        # 和 /api/history 一致：最新一条真实近况（网页近况栏顶部那行）
        "story_summary": events[-1]["description"] if events else "",
    })
