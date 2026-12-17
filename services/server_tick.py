# -*- coding: utf-8 -*-
"""服务端自主 tick（v9.0 / v10.0）：客户端关掉之后，生活继续走。

之前自主行动只由前端每 20 秒轮询 /api/idle 驱动：关掉网页/App 后，她就被冻住了，
只有再打开时补一次离线结算。这里给服务端加一个轻量后台线程：

- 每 30 秒看一次两类会话：
  · 活跃会话（最近 45 分钟还活跃、未暂停）：按 /api/idle 同样的顺序推进
    日程轨道 → 日计划兑现 → 离线结算 → 状态过期/规则 → 自主行动；
  · 生活值守（v10.0，最近 7 天出现过、未暂停，每轮最多 2 段）：玩家不在时只推进
    她自己的日计划与日子收尾（兑现事项、日终小结、缺席补写），不主动发消息或移动；
- 客户端刚轮询/正在聊天时让位（core.runtime 记录最近客户端活动，35 秒宽限 + 会话锁）；
- 后台 tick 时不允许 lead（不能替不在场的人决定一起出门）；
- 使用最近一次客户端请求缓存的 DeepSeek Key；没有就用服务端默认 Key；
  都没有时：活跃会话跳过，生活值守只做不需要模型的规则部分。

不改变 `python app.py` 的启动方式：桌面版在 app.py 的 __main__ 里启动线程，
手机内嵌版在 mobile_boot.start() 里启动；测试导入 app 时不会起线程。
"""
import threading
import time

import core.runtime as runtime
import services.autonomy as autonomy
import services.life_engine as life_engine
import services.life_tick as life_tick
import services.offline as offline
import services.state_engine as state_engine
import services.time_keeper as time_keeper
from config import (
    SERVER_TICK_ENABLED, SERVER_TICK_INTERVAL_SECONDS,
    SERVER_TICK_IDLE_GRACE_SECONDS, SERVER_TICK_ACTIVE_MINUTES,
    SERVER_TICK_MAX_CONVERSATIONS, OFFLINE_SETTLE_MIN_MINUTES,
    LIFE_ENGINE_ENABLED, LIFE_WATCH_HOURS, LIFE_WATCH_MAX_CONVERSATIONS,
)

_thread = None
_stop = threading.Event()


def _has_server_key(deepseek):
    """服务端自己是否配了可用的默认 Key（deepseek 客户端或 config）"""
    try:
        if getattr(deepseek, "api_key", "") or getattr(deepseek, "_default_api_key", ""):
            return True
    except Exception:
        pass
    try:
        from config import DEEPSEEK_API_KEY
        return bool((DEEPSEEK_API_KEY or "").strip())
    except Exception:
        return False


def _life_happened(stats):
    try:
        return bool(stats) and any(int(stats.get(k) or 0) > 0 for k in
                                   ("items", "events", "days", "backfilled"))
    except Exception:
        return False


def tick_once(db, deepseek, now=None, force=False, limit=None,
              api_key_for=None, active_minutes=None, grace=None,
              allow_lead=False, life_hours=None, life_limit=None):
    """照顾一轮会话；返回实际处理过的记录（测试/调试用）。

    两类候选：
    - 活跃会话（最近 SERVER_TICK_ACTIVE_MINUTES 分钟客户端还有活动）：沿用 9.0 的
      日程对齐 → 离线结算 → 状态规则 → 自主行动；
    - 生活值守（最近 LIFE_WATCH_HOURS 小时出现过、未暂停）：玩家不在时只推进她的
      日计划与日子收尾；不主动发消息、不移动、不替玩家决定任何事。
      客户端刚轮询/聊天时让位（由 /api/idle 顺带推进），避免两边同时动同一段生活。

    - `force=True`：测试用，忽略客户端活跃时间与 Key 检查（但仍用锁、不碰暂停/旧会话）；
    - `api_key_for(user_id)`：测试注入 Key；默认读 core.runtime 缓存。
    """
    now_ts = time.time() if now is None else float(now)
    active_min = SERVER_TICK_ACTIVE_MINUTES if active_minutes is None else float(active_minutes)
    grace_s = SERVER_TICK_IDLE_GRACE_SECONDS if grace is None else float(grace)
    since = now_ts - active_min * 60
    try:
        active_rows = db.get_tick_candidates(
            since, limit=limit or SERVER_TICK_MAX_CONVERSATIONS)
    except Exception as e:
        print(f"[后台tick] 读取会话失败: {e}")
        return []
    active_ids = {r["id"] for r in active_rows}
    rows = list(active_rows)
    if LIFE_ENGINE_ENABLED:
        try:
            watch_h = LIFE_WATCH_HOURS if life_hours is None else float(life_hours)
            life_rows = db.get_life_watch_candidates(
                now_ts - watch_h * 3600,
                limit=life_limit or LIFE_WATCH_MAX_CONVERSATIONS)
        except Exception as e:
            print(f"[后台tick] 读取值守候选失败: {e}")
            life_rows = []
        seen = set(active_ids)
        for r in life_rows:
            if r["id"] not in seen:
                rows.append(r)
                seen.add(r["id"])

    results = []
    for row in rows:
        conv_id = row["id"]
        uid = row.get("user_id")
        is_active = conv_id in active_ids
        if not force and not runtime.should_tick(conv_id, now_ts, grace_s):
            continue
        lock = runtime.lock_for(conv_id)
        if not lock.acquire(blocking=False):
            continue
        try:
            # 拿到锁后再确认一次：避免刚好和刚到的客户端请求撞上
            if not force and not runtime.should_tick(conv_id, now_ts, grace_s):
                continue
            key = api_key_for(uid) if api_key_for is not None else runtime.key_for(uid)
            has_key = bool(key) or _has_server_key(deepseek)
            # 活跃会话沿旧规则：没有可用 Key 时不做模型调用
            if is_active and not force and not has_key:
                continue
            now_min = time_keeper.init_clock(db, conv_id)
            sched = None
            life_stats = {}
            acted = None
            if is_active:
                try:
                    sched = life_tick.sync_yuxia_location(db, conv_id, now_min)
                except Exception as e:
                    print(f"[后台tick] 日程同步跳过: {e}")
                if LIFE_ENGINE_ENABLED:
                    try:
                        life_stats = life_engine.advance(
                            db, conv_id, now_min, deepseek=deepseek, api_key=key,
                            allow_llm=has_key, ensure_schedule=False)
                    except Exception as e:
                        print(f"[后台tick] 日计划推进跳过: {e}")
                try:
                    gap = offline.gap_minutes(db, conv_id, now_min)
                    offline.settle(db, conv_id, deepseek, now_min, api_key=key)
                    if gap >= OFFLINE_SETTLE_MIN_MINUTES:
                        db.touch_last_seen(conv_id)
                except Exception as e:
                    print(f"[后台tick] 离线结算跳过: {e}")
                try:
                    state_engine.expire(db, conv_id, now_min)
                    state_engine.apply_rules(db, conv_id, now_min)
                except Exception as e:
                    print(f"[后台tick] 状态规则跳过: {e}")
                try:
                    acted = autonomy.maybe_act(
                        db, conv_id, deepseek, now_min, "",
                        api_key=key, msg_count=db.get_message_count(conv_id),
                        idle=True, allow_lead=allow_lead)
                except Exception as e:
                    print(f"[后台tick] 自主行动跳过: {e}")
            elif LIFE_ENGINE_ENABLED:
                # 玩家不在：只让她自己的日子照常发生（兑现日计划、收尾日子、补写缺席）
                try:
                    life_stats = life_engine.advance(
                        db, conv_id, now_min, deepseek=deepseek, api_key=key,
                        allow_llm=has_key, ensure_schedule=True)
                except Exception as e:
                    print(f"[后台tick] 生活值守跳过: {e}")
            runtime.mark_tick(conv_id, now_ts)
            if is_active or acted or (sched and sched.get("moved")) or _life_happened(life_stats):
                results.append({
                    "conv_id": conv_id,
                    "acted": acted,
                    "scheduled_move": bool(sched and sched.get("moved")),
                    "moved_to": (sched or {}).get("to", ""),
                    "life": life_stats,
                })
        finally:
            lock.release()
    return results


def start(app, db, deepseek, interval=None):
    """启动后台线程；测试环境（app.config['TESTING']）或关闭配置时不启动。"""
    global _thread
    if not SERVER_TICK_ENABLED:
        return None
    try:
        if app is not None and app.config.get("TESTING"):
            return None
    except Exception:
        pass
    if _thread is not None and _thread.is_alive():
        return _thread
    _stop.clear()
    every = float(interval or SERVER_TICK_INTERVAL_SECONDS)

    def _loop():
        while not _stop.is_set():
            try:
                tick_once(db, deepseek)
            except Exception as e:
                print(f"[后台tick] 循环出错: {e}")
            _stop.wait(every)

    _thread = threading.Thread(target=_loop, name="yuxia-server-tick", daemon=True)
    _thread.start()
    print(f"[后台tick] 已启动：每 {int(every)} 秒；活跃窗口 {SERVER_TICK_ACTIVE_MINUTES} 分钟")
    return _thread


def stop():
    _stop.set()
    global _thread
    _thread = None


def is_running():
    return bool(_thread is not None and _thread.is_alive())
