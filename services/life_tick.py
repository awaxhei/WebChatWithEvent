# -*- coding: utf-8 -*-
"""生活轨道（v8.1）：让日程真的推动她的位置。

以前日程只是提示词里的一行字：12:20 排着「在上课」，她人却在公园/便利店；
地点只由玩家点击、自主行动、场景观察者改。于是「她有自己的生活」是假的。

这里做一件小而确定的事——**每个日程时段开始时对齐一次位置**：
- 只认已经生成并落库的当天日程（兜底模板不搬人）；
- 你们不在一起 → 她按安排去该去的地方，并记一条「尤夏去了X」；
- 你们在一起 → 她留下来陪你（这一档算她自己的选择），下个时段再跟；
- 一个时段内玩家手动带她走、或她自己走开 → 这一时段不再被日程拉回去；
- 每个时段只处理一次（`conversations.schedule_sync_key`），所以不会每轮都动。

不引入后台线程、不额外调模型：下一次打开场景 / 发消息 / 闲置心跳时顺带对齐。
"""
import core.clock as clock
import core.locations as locations
import services.schedule as schedule
import services.world_context as world_context
from config import SCHEDULE_DRIVES_LOCATION


def _block_key(now_minutes, block):
    return f"{schedule.day_of(now_minutes)}:{int(block.get('start', 0))}:" \
           f"{int(block.get('end', 0))}:{block.get('location', '')}"


def current_block(db, conv_id, now_minutes):
    """当前这一档日程（仅已缓存）；没有就 None。"""
    try:
        return schedule.cached_block_at(db, conv_id, now_minutes, "yuxia")
    except Exception:
        return None


def mark_current_block(db, conv_id, now_minutes):
    """把当前时段记为「已处理」：手动移动/自主走开之后，本时段不再被日程覆盖。"""
    block = current_block(db, conv_id, now_minutes)
    if not block or not block.get("location"):
        return ""
    key = _block_key(now_minutes, block)
    try:
        db.set_schedule_sync_key(conv_id, key)
    except Exception:
        pass
    return key


def sync_yuxia_location(db, conv_id, now_minutes):
    """按时段对齐她的位置。返回 dict（moved / reason / to / activity）或 None。"""
    if not SCHEDULE_DRIVES_LOCATION:
        return None
    block = current_block(db, conv_id, now_minutes)
    if not block or not block.get("location"):
        return None
    key = _block_key(now_minutes, block)
    try:
        if db.get_schedule_sync_key(conv_id) == key:
            return None
    except Exception:
        pass

    cur = db.get_current_location(conv_id) or ""
    player = db.get_player_location(conv_id) or ""
    if not cur or not player:
        try:
            db.set_schedule_sync_key(conv_id, key)
        except Exception:
            pass
        return None

    # 你们在一起：这一档她选择留下（陪青梅），不按课表把人拽走；下个时段再跟。
    if cur == player:
        try:
            db.set_schedule_sync_key(conv_id, key)
        except Exception:
            pass
        return {"moved": False, "reason": "co_located", "to": cur,
                "activity": block.get("activity", ""), "key": key}

    target, created = locations.resolve(db, conv_id, block.get("location"))
    if not target:
        try:
            db.set_schedule_sync_key(conv_id, key)
        except Exception:
            pass
        return None
    # 记下本时段已处理，避免下个空闲心跳又算一次
    try:
        db.set_schedule_sync_key(conv_id, key)
    except Exception:
        pass
    if target == cur:
        return {"moved": False, "reason": "already_there", "to": cur,
                "activity": block.get("activity", ""), "key": key}

    locations.switch(db, conv_id, target)
    try:
        db.clear_yuxia_activity(conv_id)
    except Exception:
        pass
    locations.log_move(db, conv_id, "yuxia", cur, target,
                       clock.format_time(now_minutes), created=created,
                       tier=world_context.SELF_TIER)
    return {"moved": True, "from": cur, "to": target,
            "activity": block.get("activity", ""),
            "created": bool(created), "key": key}


def sync_for_request(db, conv_id, now_minutes):
    """请求路径用：测试模式下保持夹具确定（除非显式 SCHEDULE_SYNC_FORCE）。"""
    try:
        from flask import current_app, has_app_context
        if has_app_context():
            cfg = current_app.config
            if cfg.get("TESTING") and not cfg.get("SCHEDULE_SYNC_FORCE"):
                return None
    except Exception:
        pass
    return sync_yuxia_location(db, conv_id, now_minutes)


__all__ = ["sync_yuxia_location", "sync_for_request", "mark_current_block",
           "current_block"]
