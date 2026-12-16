# -*- coding: utf-8 -*-
"""进程内运行时状态（v9.0 后台自主 tick 用）

不落库：
- 最近一次客户端请求携带的 DeepSeek Key（按用户缓存，桌面/手机单机都够用）；
  服务器没配默认 Key 时，后台 tick 就靠它替用户跑自主行动；
- 每个会话最近一次客户端活动（/api/chat、/api/idle、/api/atmosphere）；
  客户端还在轮询时，后台 tick 让位，避免两边同时让她行动；
- 每个会话一把锁（后台 tick 与请求路径互斥，防止同一段生活被推进两次）。
"""
import threading
import time

_lock = threading.RLock()
_keys = {}          # user_id (or None) -> api key
_conv_locks = {}    # conv_id -> RLock
_last_client = {}   # conv_id -> ts：最近一次客户端请求
_chat_active = {}   # conv_id -> ts：正在流式回复（过期自动失效）
_last_tick = {}     # conv_id -> ts：最近一次后台 tick


def remember_key(user_id, key):
    """记住客户端带来的 Key；None 作为全局兜底（单机模式）"""
    key = (key or "").strip()
    if not key:
        return
    with _lock:
        _keys[user_id] = key
        _keys[None] = key


def key_for(user_id=None):
    with _lock:
        return _keys.get(user_id) or _keys.get(None) or ""


def lock_for(conv_id):
    with _lock:
        lock = _conv_locks.get(conv_id)
        if lock is None:
            lock = threading.RLock()
            _conv_locks[conv_id] = lock
        return lock


def touch_client(conv_id, ts=None):
    """客户端刚来过（聊天/心跳/气氛）：后台 tick 先让位"""
    with _lock:
        _last_client[conv_id] = float(ts if ts is not None else time.time())


def last_client_at(conv_id):
    with _lock:
        return float(_last_client.get(conv_id, 0.0))


def mark_chat(conv_id, active=True, ts=None):
    """聊天流式开始/结束；开始后一段时间内后台 tick 不会插进来"""
    now = float(ts if ts is not None else time.time())
    with _lock:
        _last_client[conv_id] = now
        if active:
            _chat_active[conv_id] = now
        else:
            _chat_active.pop(conv_id, None)


def is_chat_active(conv_id, now=None, stale_after=120):
    now = time.time() if now is None else float(now)
    with _lock:
        started = _chat_active.get(conv_id)
    return bool(started and (now - started) < stale_after)


def should_tick(conv_id, now=None, grace=35.0):
    """客户端不在场（没有刚轮询/刚聊天）时，后台 tick 才接手"""
    now = time.time() if now is None else float(now)
    if is_chat_active(conv_id, now, stale_after=120):
        return False
    return (now - last_client_at(conv_id)) >= float(grace)


def mark_tick(conv_id, ts=None):
    with _lock:
        _last_tick[conv_id] = float(ts if ts is not None else time.time())


def last_tick_at(conv_id):
    with _lock:
        return float(_last_tick.get(conv_id, 0.0))


def reset_for_tests():
    """测试之间清空进程内状态（不碰数据库）"""
    with _lock:
        _keys.clear()
        _conv_locks.clear()
        _last_client.clear()
        _chat_active.clear()
        _last_tick.clear()
