"""
聊天路由 v4

主要变化：
- 尤夏的输出只剩 对白 / 消息 / 表情包，动作与环境交给系统
- 消息分两条通道：当面（chat）与手机（phone）；不同处一地时只能手机
- 环境描写绑定「地点 + 时段」，只在进入新场景时切换
- 上下文由上层 LLM 写成自然叙述，不塞结构化标签
- 自主行动：尤夏会主动说话、发消息、甚至自己换场景
"""
import json
import os
import random
import re
import time
from datetime import datetime

from flask import Blueprint, request, Response, jsonify

import core.clock as clock
import core.locations as locations
import core.pronoun as pronoun
import core.runtime as runtime
import core.props as props
import core.system_text as system_text
import core.scenes as scenes
import core.stickers as stickers
import core.tics as tics
import core.tokens as tokens
from core.auth import require_auth, ensure_conversation_owner, request_api_key
from core.database import ChatDB
from core.deepseek_client import DeepSeekClient
from services import (
    autonomy, checkpoint, entities, intimacy, life, life_engine, life_tick, npc,
    offline, schedule, time_keeper, world_context, world_recorder, state_engine,
)
from services.event_engine import _run_random_event, should_run_random_event
from config import (
    TIME_MANUAL_SET, TIME_KEYWORD_JUMP, SCHEDULE_ENABLED,
    CHAT_PROMPT, CHARACTER_NAME, CHAT_CHANNEL, PHONE_CHANNEL, NPC_CAP,
    STICKER_DIR, STICKER_UPLOAD_MAX_FILES, STICKER_UPLOAD_MAX_MB,
    MOOD_FACES, MOOD_DEFAULT, AUTONOMY_SPEED_DEFAULT,
    AUTONOMY_SPEED_MIN, AUTONOMY_SPEED_MAX, OFFLINE_SETTLE_MIN_MINUTES,
    CONTEXT_WINDOW_TOKENS,
)

chat_bp = Blueprint("chat", __name__)
db = None        # 由外部注入
deepseek = None  # 由外部注入

_ACT_CMD_RE = re.compile(r"^/(?:动作|推进)\s*(.*)")
_MOVE_CMD_RE = re.compile(r"^/去\s*(.+)")
_BRING_CMD_RE = re.compile(r"^/带\s*(.+)")


def _sse(payload):
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


# 分段计时（设置环境变量 YUXIA_TIMING=1 时打开，用于排查首轮延迟）
_TIMING = bool(os.environ.get("YUXIA_TIMING"))
_T0 = {"t": 0.0}


def _mark(label):
    if not _TIMING:
        return
    now = time.time()
    if not _T0["t"]:
        _T0["t"] = now
        print(f"[timing] {label}: 0 ms (起点)")
        return
    print(f"[timing] {label}: {int((now - _T0['t']) * 1000)} ms")


_CURLY_QUOTES = str.maketrans({"“": '"', "”": '"'})
# 引号修好之后，还要处理"中文冒号"：{"消息"： "..."}
_COLON_AFTER_QUOTE = re.compile(r'(?<=["])\s*[：:]\s*')

# 模型偶尔会自己加个说话人前缀（"尤夏：……别揉。"）。台词里不该有名字和冒号，
# 而且一旦它这么写，多半整段都不是合法 JSON，落到兜底路径就直接显示了。
_SPEAKER_PREFIX = re.compile(r"^\s*(?:尤夏|青梅|她|我|对方|旁白)\s*[:：]\s*")


_SENT_END = re.compile(r"(?<=[。！？…!?])")


def _split_long(text, limit=24):
    """把一条过长的台词按句号拆短。

    她的人设是「一条最多 20 字」，但模型偶尔写成 30-60 字的一段。
    与其整段塞进一个气泡，不如按句读拆成几条——节奏对，前端的多条气泡也更好看。
    """
    text = (text or "").strip()
    if not text or len(text) <= limit:
        return [text] if text else []
    pieces = [p.strip() for p in _SENT_END.split(text) if p.strip()]
    out, buf = [], ""
    for piece in pieces:
        if len(buf) + len(piece) <= limit:
            buf += piece
            continue
        if buf:
            out.append(buf)
        while len(piece) > limit:
            out.append(piece[:limit])
            piece = piece[limit:]
        buf = piece
    if buf:
        out.append(buf)
    return out or [text]


_SENT_SPLIT_RE = re.compile(r"(?<=[。！？!?])")

# 一轮里最多几条动作旁白
MAX_ACTIONS_PER_REPLY = 2

# 动作的对象：v8.5 起主对话不再要求她填 `对谁`，由世界记录员从这一轮里判断；
# 她也可能按旧习惯自己写 `对谁`，两种都认。异地时碰到青梅的动作不成立——
# 不用「抱、摸、递、靠……」这种词表去猜，词表既挡不全，也会误伤
# 「靠着窗台」「摸口袋」这些她一个人做得出来的事。
_ACTION_TARGETS = {"青梅", "你", "对方", "她"}

_OBSERVER_FIELDS = ("接触", "对谁", "道具", "物件", "人物", "说话人", "状态")


def _bubble_parts(text, limit=24, max_parts=5):
    """一句回复拆成几个气泡：她的多个短句应该一条一条发，而不是挤在一起

    - 先按句号/问号/感叹号切开（省略号不切，那是停顿）
    - 单段还是太长（> limit）再按逗号硬拆
    """
    text = (text or "").strip()
    if not text:
        return []
    out = []
    for part in (p.strip() for p in _SENT_SPLIT_RE.split(text)):
        if not part:
            continue
        out.extend(_split_long(part, limit=limit))
    return (out or [text])[:max_parts]

def _strip_speaker(text):
    """去掉台词开头的「尤夏：」这类前缀（只剥一层，不动正文）"""
    return _SPEAKER_PREFIX.sub("", (text or "").strip(), count=1).strip()


def _normalize_quotes(text):
    """模型偶尔会用中文引号和中文冒号当 JSON 语法（{“对白”：“……”}），先掰回来再解析"""
    out = (text or "").translate(_CURLY_QUOTES)
    return _COLON_AFTER_QUOTE.sub(": ", out)


def _extract_json_objects(text):
    """按括号配对提取模型输出里的 JSON 对象（容忍折行、多余文字）"""
    out, depth, start, in_str, esc = [], 0, -1, False, False
    for i, ch in enumerate(text or ""):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and start >= 0:
                try:
                    obj = json.loads(text[start:i + 1])
                    if isinstance(obj, dict):
                        out.append(obj)
                except json.JSONDecodeError:
                    pass
                start = -1
    return out


def _rewrite_stream(chunks, rewrite):
    """边收边把完整的 JSON 对象改写后再发，不是 JSON 的文本原样发。

    客户端本来就是等一个完整的 JSON 对象再渲染成气泡，所以按对象转发不影响显示：
    一个气泡整体出现，而不是逐字出现。
    """
    buf, scan, emitted = "", 0, 0
    decoder = json.JSONDecoder()

    def flush_to(pos):
        nonlocal emitted
        if pos <= emitted:
            return ""
        text = buf[emitted:pos]
        emitted = pos
        return text

    for chunk in chunks:
        buf += chunk
        while True:
            start = buf.find("{", scan)
            if start < 0:
                out = flush_to(len(buf))
                scan = len(buf)
                if out:
                    yield out
                break
            try:
                obj, end = decoder.raw_decode(buf, start)
            except ValueError:
                # 还没收完（或根本不是 JSON）：先把对象之前的话发出去
                out = flush_to(start)
                scan = start
                if out:
                    yield out
                break
            if not isinstance(obj, dict):
                scan = end
                continue
            prefix = flush_to(start)
            text = json.dumps(rewrite(obj), ensure_ascii=False)
            emitted = end
            scan = end
            yield prefix + text
    if emitted < len(buf):
        yield buf[emitted:]


def _co_located(conv_id):
    return db.get_player_location(conv_id) == db.get_current_location(conv_id)


def _reset_brief(conv_id):
    """地点变了，缓存的情境叙述就过期了（它还写着"你在客厅"）"""
    try:
        db.set_context_brief(conv_id, "", 0)
    except Exception:
        pass


def _log_move(conv_id, who, from_location, to_location, created=False):
    """换地方要留痕：她下一轮才知道人走了、还是跟过来了"""
    try:
        story_time = clock.format_time(time_keeper.init_clock(db, conv_id))
    except Exception:
        story_time = ""
    tier = world_context.SELF_TIER if who == "yuxia" else ""
    moved = locations.log_move(db, conv_id, who, from_location, to_location,
                               story_time, created=created, tier=tier)
    if moved and who in ("yuxia", "both"):
        # 她换了地方，之前"你此刻在做"的事就作废了（别再说自己在原来那屋煮面）
        try:
            db.clear_yuxia_activity(conv_id)
        except Exception:
            pass
    if moved:
        _reset_brief(conv_id)
    return moved


def _stored_user_content(sticker_path, sticker_desc, text, emotion=""):
    """玩家发表情包时，库里存成一条图片消息（前端/App 渲染成图）；普通消息原样存"""
    if not sticker_path:
        return text
    return json.dumps({
        "表情包": sticker_path,
        "url": stickers.url_for(sticker_path),
        "desc": sticker_desc,
        "emotion": emotion,
    }, ensure_ascii=False)


def _sticker_feeling(sticker_row):
    """表情包代表的那股情绪：优先用情绪桶（委屈/无语/撒娇…），没有就用原词"""
    if not sticker_row:
        return ""
    emotion = (sticker_row.get("emotion") or "").strip()
    return stickers.canonical_emotion(emotion) or emotion


def _parse_sticker_message(content):
    """图片消息（{"表情包": 路径, "url": ...}）→ dict；不是就返回 None

    注意她自己的 JSON 里也有「表情包」字段（存的是情绪词），所以必须靠 url 区分。
    """
    raw = (content or "").strip()
    if not raw.startswith("{") or '"表情包"' not in raw:
        return None
    try:
        obj = json.loads(raw)
    except Exception:
        return None
    if isinstance(obj, dict) and obj.get("表情包") and obj.get("url"):
        return obj
    return None


def _as_context_content(row):
    """把一条库里的消息转成喂给模型的内容。

    - 玩家发的表情包转成"（青梅发来一个表情包，情绪是「无语」，画面是：…）"
      ——重点是「情绪」这两个字：她以前只看到画面描述，就会去比较像不像自己，
      回一句「那个不像尤夏」；
    - 手机通道的她本人的话是纯文本，包回 {"消息": ...}，让历史看起来和输出格式一致；
    - 当面通道存的就是她输出的 JSON（对白/表情包），原样回灌，顺带强化格式；
    - NPC 的话拆成"名字：台词"，不然她会以为是自己说的。
    """
    content = row.get("content") or ""
    channel = row.get("channel") or "chat"
    if row.get("role") == "user":
        sticker = _parse_sticker_message(content)
        if sticker:
            label = sticker.get("desc") or sticker.get("表情包") or "表情包"
            feel = (sticker.get("emotion") or "").strip()
            if feel:
                return f"（青梅发来一个表情包，情绪是「{feel}」，画面是：{label}）"
            return f"（青梅发来一个表情包，画面是：{label}）"
    if channel == "npc":
        try:
            data = json.loads(content)
            if isinstance(data, dict):
                return f"{data.get('name', '路人')}：{data.get('text', '')}"
        except Exception:
            pass
        return content
    if row["role"] == "assistant" and channel == PHONE_CHANNEL:
        speaker = (row.get("speaker") or "").strip()
        if speaker:
            # 手机里第三个人发来的消息：写成「妈妈：……」，她就不会当成自己说的
            return f"{speaker}（手机）：{content}"
        return json.dumps({"消息": content}, ensure_ascii=False)
    if row["role"] == "assistant" and channel == "action":
        # 她自己的动作（模型给的「动作」字段、自主行动做下的事）也回灌成同一种格式，
        # 两个模型共用一条时间线，她下一轮才知道自己手上刚动过什么。
        # 带上时间：动作是「几点做的」，不是一句漂浮的台词。
        payload = {"动作": content}
        minutes = int(row.get("story_minutes") or 0)
        if minutes:
            payload["时间"] = clock.format_time(minutes)
        return json.dumps(payload, ensure_ascii=False)
    return content


def _context_rows(conv_id, budget=None):
    """按 token 预算选最近的一段对话，返回 (保留的行, 被挤出去的行)

    以前是按条数（10 条）：中文一条长的就顶掉一整轮，而且可能从
    "一句话被拆成的第三个气泡"中间切开，模型看到半句话就接不下去。

    现在按 dsh / compaction 的思路：从最新的一轮往前累加 token，
    够预算就停；**以玩家的一轮为最小单位**，不切断一轮里的多个气泡和动作行。
    已经被检查点覆盖的消息（id <= checkpoint_upto）不再进窗口。
    """
    if budget is None:
        budget = CONTEXT_WINDOW_TOKENS
    try:
        upto = db.get_checkpoint(conv_id)[1]
    except Exception:
        upto = 0
    rows = [m for m in db.get_messages(conv_id)
            if (m.get("channel") or "chat")
            in (CHAT_CHANNEL, PHONE_CHANNEL, "npc", "action")
            and int(m.get("id") or 0) > upto]
    if not rows:
        return [], []

    # 分轮：玩家的一句话开一个新单位，她的多条气泡/动作/旁白都挂在同一轮上
    units = []
    for row in rows:
        if row.get("role") == "user" or not units:
            units.append([row])
        else:
            units[-1].append(row)

    kept_units = []
    used = 0
    for unit in reversed(units):
        cost = sum(tokens.estimate_message(r) for r in unit)
        # 最新一轮无论多大都要留着，否则模型手里没有任何一句话
        if kept_units and used + cost > budget:
            break
        kept_units.insert(0, unit)
        used += cost

    keep_count = len(kept_units)
    kept = [row for unit in kept_units for row in unit]
    dropped = [row for unit in units[:len(units) - keep_count] for row in unit]
    return kept, dropped


def _messages_from_rows(rows, with_images=True):
    """把库里的行转成喂给模型的消息（表情包会把图片本身挂上去）"""
    msgs = [{"role": m["role"], "content": _as_context_content(m)} for m in rows]
    if not with_images:
        return msgs
    return _attach_sticker_images(rows, msgs)


def _context_window(conv_id, budget=None, with_images=True):
    """当面 + 手机 + NPC + 动作 合成一条时间线。

    之前只取当前通道的历史：切到手机就忘了刚当面说过的话，切回当面又不记得
    手机里聊了什么，两边各说各的。

    表情包消息会把**图片本身**挂上去（不只是标签文字）：她真的能看见那张图。
    """
    return _messages_from_rows(_context_rows(conv_id, budget)[0], with_images)


# 一轮里最多挂几张图：图片很占额度，重点是"这两张长什么样"，
# 历史里更早的表情包有文字描述就够了。
MAX_CONTEXT_IMAGES = 3
# 只往回看最近几条：再早的表情包早聊过去了，不必每轮都重发一遍图
STICKER_IMAGE_WINDOW = 4
# 单张图的体积上限：表情包里 90% 在 1.2 MB 以内，更大的直接退回文字描述，
# 免得手机上一轮请求多背几 MB 的 base64。
MAX_IMAGE_BYTES = 1200 * 1024

_VISION_MIME = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


def _sticker_image_part(rel_path, detail="low"):
    """表情包 → 多模态消息里的 image_url 片段；读不出来/太大就返回 None"""
    rel_path = (rel_path or "").replace("\\", "/")
    if not rel_path:
        return None
    abs_path = os.path.join(STICKER_DIR, rel_path.replace("/", os.sep))
    mime = _VISION_MIME.get(os.path.splitext(abs_path)[1].lower())
    if not mime:
        return None          # gif 这类动画图模型读不了，退回文字描述
    try:
        with open(abs_path, "rb") as f:
            raw = f.read()
    except OSError:
        return None
    if not raw or len(raw) > MAX_IMAGE_BYTES:
        return None
    import base64
    b64 = base64.b64encode(raw).decode("ascii")
    return {"type": "image_url",
            "image_url": {"url": f"data:{mime};base64,{b64}", "detail": detail}}


def _her_sticker_path(row):
    """她发的表情包（库里存的是情绪词）→ 当时会显示的那张图

    /api/stickers/match 是确定性的（同样的库、同样的词 → 同样的图），
    所以这里能还原出前端当时画的那一张。
    """
    if row.get("role") != "assistant":
        return ""
    try:
        obj = json.loads(row.get("content") or "")
    except Exception:
        return ""
    if not isinstance(obj, dict) or not obj.get("表情包") or obj.get("url"):
        return ""
    try:
        hits = stickers.match(db, str(obj["表情包"]), top_k=1)
    except Exception:
        return ""
    return (hits[0].get("path") or "") if hits else ""


def _attach_sticker_images(rows, msgs):
    """把这一轮该给她看的图挂到"他这条消息"上。

    API 不允许 assistant 消息里带图（实测 400），所以她的表情包也只能
    借他这一轮的消息送进去，用一句说明标清楚哪张是谁的：
    - 他刚发的表情包 → 她终于能看图，而不只是读标签；
    - 她上一条自己发的 → 下一轮她能看见自己发出去的是哪张。
    """
    if not rows or not msgs:
        return msgs
    # 他这一轮那句话：可能是最后一条，也可能后面还跟着 NPC 的回话
    anchor = None
    for i in range(len(rows) - 1, -1, -1):
        if rows[i].get("role") == "user":
            anchor = i
            break
    if anchor is None:
        return msgs

    parts, labels = [], []
    his_done = False
    for i in range(anchor, max(-1, anchor - STICKER_IMAGE_WINDOW), -1):
        if len(parts) >= MAX_CONTEXT_IMAGES:
            break
        row = rows[i]
        path, who = "", ""
        if row.get("role") == "user":
            his = _parse_sticker_message(row.get("content"))
            if his and not his_done:
                path, who = his.get("表情包"), "他"
        else:
            path, who = _her_sticker_path(row), "你"
        if not path:
            continue
        part = _sticker_image_part(path)
        if not part:
            continue
        parts.append(part)
        labels.append(who)
        if who == "他":
            his_done = True

    if not parts:
        return msgs
    # 按时间顺序摆（旧的在前面），说明文字里的序号才对得上
    parts.reverse()
    labels.reverse()
    base = msgs[anchor]["content"]
    if not isinstance(base, str):
        return msgs
    notes = [f"图 {n} 是{'他发来的' if who == '他' else '你上一条自己发出去的'}表情包。"
             for n, who in enumerate(labels, 1)]
    msgs[anchor]["content"] = [{"type": "text", "text": base + "\n" + "".join(notes)}] + parts
    return msgs


def _event_feed(conv_id, events):
    """给近况事件补上真实日期标签，供界面按「12月15日 周二」分组。"""
    try:
        return clock.decorate_events(events, db.get_life_start_date(conv_id))
    except Exception:
        return events


def _scene_payload(conv_id, api_key):
    now = time_keeper.init_clock(db, conv_id)
    view = scenes.scene_view(db, conv_id, locations.get_current(db, conv_id), now,
                             deepseek, api_key=api_key)
    view["locations"] = locations.list_names(db, conv_id)
    view["story_time"] = clock.format_time(now)
    view["story_minutes"] = now
    # 客户端可以拿它自己往前走：故事时间跟着真实时间流，界面上的钟不该只在
    # 进页面/发消息时才动一下
    view["sync_at"] = time.time()
    view["unread"] = db.get_phone_unread(conv_id)
    view["paused"] = db.is_paused(conv_id)
    try:
        view["life_start_date"] = db.get_life_start_date(conv_id)
        view["wall_time"] = clock.format_wall_time(now, view["life_start_date"])
    except Exception:
        view["life_start_date"] = ""
        view["wall_time"] = ""
    # 她的心情（界面头像画成对应的颜文字）与行动速度
    try:
        view["mood"] = db.get_yuxia_mood(conv_id) or MOOD_DEFAULT
        view["mood_face"] = MOOD_FACES.get(view["mood"], MOOD_FACES[MOOD_DEFAULT])
        view["speed"] = db.get_speed(conv_id, AUTONOMY_SPEED_DEFAULT)
    except Exception:
        view["mood"] = MOOD_DEFAULT
        view["mood_face"] = MOOD_FACES[MOOD_DEFAULT]
        view["speed"] = AUTONOMY_SPEED_DEFAULT
    # 现场有谁（NPC），前端可以显示"在场：老板"
    # 只在两个人当面相处的公共场合列出来：手机里、私人空间里都不会有第三人
    try:
        loc = view.get("location")
        if view.get("co_located"):
            people = [n for n in db.get_npcs(conv_id) if n.get("location") == loc]
            # 私人空间里只列剧情明确点名的人（妈妈/室友），不列路边刷出来的路人
            if npc.is_private(db, conv_id, loc):
                people = [n for n in people if npc.is_regular(n)]
            view["npcs"] = people
        else:
            view["npcs"] = []
    except Exception:
        view["npcs"] = []
    return view


# ──────────────────────────────────────────────
# 主聊天
# ──────────────────────────────────────────────

@chat_bp.route("/api/chat", methods=["POST"])
@require_auth
def chat():
    data = request.get_json() or {}
    conv_id = data.get("conversation_id", "")
    user_message = (data.get("message") or "").strip()
    # 玩家可以发一张表情包代替打字：sticker 传表情包相对路径
    sticker_path = (data.get("sticker") or "").strip().replace("\\", "/")
    sticker_row = db.get_sticker(sticker_path) if sticker_path else None
    sticker_feel = ""
    sticker_desc = ""
    if sticker_path and not sticker_row:
        return jsonify({"error": "表情包不存在"}), 400
    user_id = request.user_id
    api_key = request_api_key()
    if not sticker_path and not user_message:
        return jsonify({"error": "消息不能为空"}), 400
    if sticker_row:
        # 她读到的是一句人话，库里存的则是一条"图片消息"（前端/App 渲染成图）。
        # 这里先说「情绪」，再说画面：表情包是他此刻的表情，不是在说谁长得像谁。
        sticker_feel = _sticker_feeling(sticker_row)
        sticker_desc = stickers.describe(db, sticker_path)
        if sticker_feel:
            user_message = system_text.sticker_received(sticker_desc, sticker_feel)
        else:
            user_message = system_text.sticker_received(sticker_desc)

    _T0["t"] = 0.0
    _mark("请求进入")

    if not conv_id or not db.conversation_belongs_to(conv_id, user_id):
        # 客户端没带会话 id 时也别悄悄开一个平行世界：和「新会话」一样接着上一段生活。
        src = ""
        try:
            src = db.get_life_source(user_id)
        except Exception:
            src = ""
        conv_id = db.create_conversation(user_id)
        if src:
            try:
                db.inherit_life(src, conv_id, now_minutes=time_keeper.init_clock(db, src))
            except Exception as e:
                print(f"[生活] 自动新会话继承失败: {e}")

    locations.ensure_defaults(db, conv_id)
    # v9.0：告诉后台 tick「客户端正在聊天」，别在同一段生活上同时推进
    try:
        runtime.mark_chat(conv_id, True)
    except Exception:
        pass
    _mark("会话/地点初始化")

    is_push_cmd = False
    act_match = _ACT_CMD_RE.match(user_message)
    if act_match:
        # 「你的动作」模式：玩家写的是他做的事，不是他说的台词。
        # 直接作为一行旁白放进时间线（「（青梅把拖鞋放到她脚边。）」），
        # 她自己会像读到世界里发生的事一样接下去——不需要额外告诉她"这一轮是动作"。
        is_push_cmd = True
        player_action = act_match.group(1).strip() or "轻轻碰了碰她"
        user_message = system_text.player_action(player_action)

    # 玩家主动移动：/去 地点（一个人走）、/带 地点（拉着尤夏一起走）
    moved = False
    moved_together = False
    move_match = _MOVE_CMD_RE.match(user_message)
    bring_match = _BRING_CMD_RE.match(user_message)
    if move_match:
        target, created = locations.resolve(db, conv_id, move_match.group(1))
        if target:
            from_player = db.get_player_location(conv_id)
            db.set_player_location(conv_id, target)
            _log_move(conv_id, "player", from_player, target, created)
            user_message = system_text.move_player(target)
            moved = True
    elif bring_match:
        if db.get_current_location(conv_id) != db.get_player_location(conv_id):
            user_message = system_text.move_blocked(bring_match.group(1))
        else:
            from_yuxia = db.get_current_location(conv_id)
            target, created = locations.switch_both(db, conv_id, bring_match.group(1))
            if target:
                _log_move(conv_id, "both", from_yuxia, target, created)
                user_message = system_text.move_together(target)
                moved = True
                moved_together = True

    # v8.1：先按时段对齐她的位置（只认已缓存的日程；在一起/手动带走过的不动）。
    # 放在 /带、/去 之后：一起走时已经同处一地，不会被课表拉走。
    sched_move = None
    try:
        sched_move = life_tick.sync_for_request(
            db, conv_id, time_keeper.init_clock(db, conv_id))
    except Exception as e:
        print(f"[生活轨道] 同步跳过: {e}")

    # v10.0：先把她今天已经到点的日计划事项兑现成事件（规则，不调模型），
    # 让她回来时接得上自己今天做过的事，也让离线结算看到已经记下的事。
    # 「安静一会儿」期间不推进她的日子，只正常回话。
    try:
        if not db.is_paused(conv_id):
            life_now = time_keeper.init_clock(db, conv_id)
            life_engine.advance(db, conv_id, life_now, deepseek=None,
                                allow_llm=False, close=False, ensure_schedule=False)
    except Exception as e:
        print(f"[生活值守] 回话前兑现跳过: {e}")

    # 你离开的这段时间她也在过日子：先结算，再回你这句话
    try:
        offline_now = time_keeper.init_clock(db, conv_id)
        offline.settle(db, conv_id, deepseek, offline_now, api_key=api_key)
    except Exception as e:
        print(f"[离线] 结算跳过: {e}")
    try:
        db.touch_last_seen(conv_id)
    except Exception:
        pass

    yuxia_loc = db.get_current_location(conv_id)
    player_loc = db.get_player_location(conv_id)
    co_located = player_loc == yuxia_loc
    # 玩家可以指定用手机发（即使同处一地），否则按是否同处一地决定
    requested = (data.get("channel") or "").strip()
    channel = requested if requested in (CHAT_CHANNEL, PHONE_CHANNEL) else (
        CHAT_CHANNEL if co_located else PHONE_CHANNEL)
    can_speak = channel == CHAT_CHANNEL

    # 现场有没有玩家正在搭话的 NPC：
    # 「在跟谁说话」只交给模型判断（不再用正则猜句首称呼——以前 "hey?" 会凭空
    # 冒出一个叫 hey 的 NPC）。这里先找回现场的，认不出来就问一次小模型。
    #
    # 但只有「当面 + 公共场合」才可能有第三人：
    # 手机里只有你们两个人，角色房间、公寓玄关这类私人空间也不该站着陌生人。
    npc_ok = channel == CHAT_CHANNEL
    addressed_npc = None
    phone_npc = None
    if not sticker_row:
        if npc_ok:
            addressed_npc = npc.resolve_addressed(db, conv_id, player_loc, user_message,
                                                  deepseek, api_key=api_key)
        elif channel == PHONE_CHANNEL:
            # 手机里也能跟联系人说话：尤夏提到的人、或者玩家点名的人
            phone_npc = npc.resolve_phone_addressed(db, conv_id, user_message)

    # 先取当前故事时间：玩家这句话也要带上真正说出口的时刻（以前 user 行是 0，
    # 「你一下午没回我」这种时间感就长不出来）。关键词跳时已关闭，提前取安全。
    now_minutes, keyword_jump = time_keeper.apply_message_tick(
        db, conv_id, "" if sticker_row else user_message)
    story_time = clock.format_time(now_minutes)
    try:
        life_start_date = db.get_life_start_date(conv_id)
    except Exception:
        life_start_date = ""
    wall_time = clock.format_wall_time(now_minutes, life_start_date)
    db.add_message(conv_id, "user",
                   _stored_user_content(sticker_path, sticker_desc, user_message, sticker_feel),
                   channel=channel, scene=player_loc, story_minutes=now_minutes)
    db.touch_conversation(conv_id)
    # 记下"她说完之后，玩家隔了多久才回"：等待时长按这个自适应
    prev_yuxia_at, _prev_channel = db.get_last_yuxia(conv_id)
    if prev_yuxia_at:
        latency = time.time() - prev_yuxia_at
        if 1 <= latency < 3600:
            db.update_reply_latency(conv_id, latency)
    db.set_last_user_at(conv_id, time.time())

    all_messages = db.get_messages(conv_id)
    user_msgs = [m for m in all_messages if m["role"] == "user"]
    if len(user_msgs) == 1:
        # 发表情包开的头：别把"（青梅发来一个表情包：…）"整句当标题
        title = "表情包" if sticker_row else user_message[:20] + (
            "..." if len(user_message) > 20 else "")
        db.update_conversation_title(conv_id, title)

    msg_count = db.get_message_count(conv_id)
    # 此刻贴得有多近：0 没接触 / 1 碰到 / 2 亲密接触。
    # 只在同一地点时才放宽她的动作条数——手机里碰不到对方。
    # 会话里还从来没有过接触声明时（老对话升级后的第一轮），先让模型判一次；
    # 之后以她自己回复里的 `接触` 为准。
    if co_located:
        try:
            _level, _at = db.get_contact_level(conv_id)
            # 还没有过声明，或上次判定已经过去一阵：先判一次当前氛围。
            # 之后每一轮回复完、她没自己写 `接触` 时，还会再补判一次。
            if _at == 0 or (now_minutes - _at) > 10:
                intimacy.classify(db, conv_id, deepseek, api_key, now_minutes)
        except Exception as e:
            print(f"[接触判定] 跳过: {e}")
    heat = intimacy.level(db, conv_id) if co_located else 0
    _mark("时钟推进")

    # 预热当前场景的环境描写（后台线程，不阻塞回复）：让前端首屏更快拿到文字
    try:
        scenes.ensure_description(db, conv_id, yuxia_loc, now_minutes, deepseek,
                                  api_key, background=True)
        if player_loc != yuxia_loc:
            scenes.ensure_description(db, conv_id, player_loc, now_minutes, deepseek,
                                      api_key, background=True)
    except Exception as e:
        print(f"[场景] 预热失败: {e}")

    _mark("事实块准备")

    # v19：不再写逐句记忆，也不再让情境撰写器替她编「此刻的心理」。
    # 她读到的是实时事实（时间/地点/日程/你们之间/最近发生的事）+ 最近对话。

    # 她此刻的状态（清醒 / 睡眠 / 迷糊 / 兴奋 / 饥饿 / 饱腹）：
    # 先按时间规则落一次（到点就睡、天亮迷糊），再把当前状态写进提示词。
    #
    # 「到点睡着」只由世界说一句「尤夏睡着了」，**不再拦她的回复**：
    # 以前睡着就直接早退、不调对话模型，半夜跟她说「你最怕什么」完全没人应。
    # 现在她睡过去之后，你开口她就迷迷糊糊醒过来，接着聊。
    prev_state = ""
    try:
        prev_state = db.get_yuxia_state(conv_id)
    except Exception:
        pass
    state_engine.expire(db, conv_id, now_minutes)
    state_engine.apply_rules(db, conv_id, now_minutes)
    fell_asleep = state_engine.is_asleep(db, conv_id) and prev_state != "睡眠"
    woke_up = False
    if state_engine.is_asleep(db, conv_id):
        # 直接醒过来：不再花一次小模型判别（她说到底是要回话的）。
        # 记下醒来的时刻：夜里接下来 40 分钟不再判她睡着。
        state_engine.set_state(db, conv_id, "迷糊", now_minutes)
        woke_up = bool(user_message)

    channel_rule = (
        "你们此刻在同一个地方，可以当面说话（用「对白」）。"
        "大多数时候只说话就好；动作可有可无，不需要每句话都配一个动作。"
        if can_speak else
        "你们此刻不在一起，只能用「消息」联系，不要输出对白。"
        f"**你们不在一起，看不见对方**：`动作` 只写她一个人在{yuxia_loc}做得出来的事——"
        "走动、坐下、拿起东西、看手机、收拾、换衣服；动作的宾语只能是她自己、或她身边的东西。"
        "想对青梅做什么，写进 `消息` 里说（「想抱你」「等你回来」），不要写成动作。"
        "她发来括号里的动作（「（抱住她）」）只是她打的一行字，当成一句文字回。"
        "她在这边自己做的事可以写进 `动作`，系统会当旁白记下来。"
    )
    # 格式提醒放在最后：模型对 system prompt 末尾的指令最敏感
    format_rule = ("【格式】每一条输出都必须是完整的 JSON 对象，以 { 开头、以 } 结尾；"
                   "不要用纯文本回应。没有要写的字段就别写，不必为了填格式凑动作。")
    # 世界块放在最前面：她得先知道刚刚出了什么事，才谈得上回应
    world = world_context.world_block(db, conv_id, now_minutes, events_limit=6)
    # 她自己最近做过的事（日计划兑现 / 离线 / 自主行动）：让她接得上自己的日子
    self_did = world_context.recent_self_events_block(db, conv_id, now_minutes)
    # 人在哪儿是每轮的实时事实：玩家在界面上换场景不会说话
    place = world_context.place_block(db, conv_id, yuxia_loc, player_loc)
    # 你们之间：她记得的事（青梅是什么样的人、说好了什么、哪些片段值得留）
    life_here = life.life_block(db, conv_id)
    scene_here = world_context.scene_line(db, conv_id, yuxia_loc, now_minutes)
    # 现场还有谁（煎饼摊老板这类）：手机里不列人
    npcs_here = npc.present_block(db, conv_id, player_loc) if npc_ok else ""
    # 此地的实物（环境描写登记下来的）：让她提到杯子、毯子时是同一个
    props_here = props.block(db, conv_id, yuxia_loc)
    # 手机里的联系人（妈妈、室友这类）：她可以在这里被提到、被回消息
    contacts_here = npc.contacts_block(db, conv_id)
    # 此刻的日程：原本的安排；与实际位置不一致时以眼前为准
    schedule_here = (schedule.describe(db, conv_id, now_minutes, "yuxia",
                                      deepseek, api_key,
                                      actual_location=yuxia_loc)
                     if SCHEDULE_ENABLED else "")
    # 她今天后面还有自己的安排（课/饭/图书馆/睡觉）：不是只有眼前这一句
    plan_here = (schedule.day_plan(db, conv_id, now_minutes, "yuxia", limit=2)
                 if SCHEDULE_ENABLED else "")
    state_block = state_engine.block(db, conv_id)
    # 贴在一起的时候，她的反应要写得比平时多（见 services/intimacy.py）
    contact_block = intimacy.chat_block(heat, co_located)
    # 口头禅额度：最近几条消息里已经「唔姆」过，这一轮就让模型一句都别说。
    # 它模仿的是自己前面的消息，只写人设里的频率规矩压不住。
    tic_hint = ""
    if tics.recent_usage(db, conv_id):
        tic_hint = ("【口头禅额度】最近几条消息里「唔姆」已经出现过。这一轮一次都不要说；"
                    "它不是每条消息的开头，真的在权衡的时候偶尔漏一次就够。")
    # 她的动作不单独成块：它作为一条 action 消息在历史时间线里（见 _context_window），
    # 两个模型读同一份历史，就不必在提示词里再强调一遍。
    blocks = "\n\n".join(b for b in (world, self_did, place, life_here, scene_here,
                                     schedule_here, plan_here, props_here, npcs_here,
                                     contacts_here, state_block, contact_block,
                                     tic_hint) if b)
    system_prompt = f"{CHAT_PROMPT}\n\n"
    if blocks:
        system_prompt += f"{blocks}\n\n"
    system_prompt += f"{channel_rule}\n\n{format_rule}"
    _mark("提示词组装完成（准备开始流式）")

    def generate():
        full = ""
        first_chunk_at = [None]
        # 口头禅限流：一轮最多留一个「唔姆」，最近说过就一个都不留（见 core/tics.py）
        tic = tics.Budget(tics.budget_for(db, conv_id))

        def rewrite(obj):
            for key in ("对白", "消息", "动作"):
                if obj.get(key):
                    obj[key] = tic.clean(str(obj[key]))
            return obj

        yield _sse({"type": "conv_id", "id": conv_id})
        yield _sse({"type": "story_time", "content": story_time,
                    "wall_time": wall_time, "life_start_date": life_start_date,
                    "minutes": now_minutes,
                    "jump": keyword_jump, "reason": "关键词规则" if keyword_jump else ""})
        if moved:
            yield _sse({"type": "scene_changed",
                        "scene": _scene_payload(conv_id, api_key)})
        # 她按今天的安排去了该去的地方（聊天中途跨了时段，或这一档还没对齐过）
        if sched_move and sched_move.get("moved"):
            yield _sse({"type": "autonomy", "action": "move", "scheduled": True,
                        "content": f"尤夏去了{sched_move['to']}",
                        "location": sched_move["to"],
                        "scene": _scene_payload(conv_id, api_key)})

        # 到点了：先让世界说一句她睡着了，再接她的回应。
        # 只在同一个地方才播报：手机里看不到她睡着还是睁眼，这条旁白只该在当面出现。
        if fell_asleep and co_located:
            note = system_text.note(system_text.FALL_ASLEEP)
            db.add_message(conv_id, "assistant", note, channel="state", scene=yuxia_loc,
                           story_minutes=now_minutes)
            yield _sse({"type": "yuxia_state", "content": note})

        if woke_up and co_located:
            yield _sse({"type": "yuxia_state",
                        "content": system_text.wake_up()})

        # 先说 NPC 的话：她得等人家回完，再接话才自然
        if addressed_npc:
            npc_text = npc.reply(db, conv_id, addressed_npc, user_message, deepseek,
                                 api_key=api_key)
            if npc_text:
                yield _sse({"type": "npc", "name": addressed_npc.get("name") or "店员",
                            "content": npc_text})
        # 手机里的联系人回消息：和尤夏的消息混在同一个手机面板里，带名字
        if phone_npc:
            phone_text = npc.phone_reply(db, conv_id, phone_npc, user_message, deepseek,
                                         api_key=api_key, story_minutes=now_minutes)
            if phone_text:
                yield _sse({"type": "npc_phone", "name": phone_npc.get("name") or "对方",
                            "content": phone_text})
                db.touch_last_seen(conv_id)

        # 窗口按 token 预算选；掉出去的那段并进检查点，检查点放在历史最前面。
        # 前台不等摘要：这一轮照常用窗口，摘要写完下一轮生效（失败也只是照旧）。
        kept_rows, dropped_rows = _context_rows(conv_id)
        context_messages = _messages_from_rows(kept_rows)
        try:
            checkpoint_text = db.get_checkpoint(conv_id)[0]
        except Exception:
            checkpoint_text = ""
        context_messages = checkpoint.inject(context_messages, checkpoint_text)
        if dropped_rows:
            checkpoint.fold_async(db, conv_id, dropped_rows, deepseek, api_key=api_key)
        for chunk in _rewrite_stream(
                deepseek.chat_stream(context_messages, system_prompt,
                                     api_key_override=api_key), rewrite):
            if first_chunk_at[0] is None:
                first_chunk_at[0] = time.time()
                _mark("AI A 首个 token")
            full += chunk
            yield _sse({"type": "chunk", "content": chunk})

        _mark("AI A 输出完成")
        # 注意要用「全部消息数」：get_message_count 只数玩家消息，不会变
        wrote_before = db.get_total_message_count(conv_id)
        # v8.5：她只负责说话/做事/表情/心情；这一轮世界里的变化（东西、人、
        # 说话人、接触程度、状态）由记录员读出来，再合进落库。
        world_fields = _observe_world(conv_id, full, yuxia_loc, co_located,
                                      now_minutes, api_key)
        # 传「是否同处一地」：异地时动作照收（她在自己那边做事），但不允许写身体接触
        reply = _persist_reply(conv_id, full, can_speak, yuxia_loc, now_minutes, channel,
                               allow_actions=co_located,
                               max_actions=4 if heat >= 2 else (3 if heat == 1 else 2),
                               action_limit=32 if heat >= 2 else 24, heat=heat,
                               sidecar=world_fields)
        actions = reply["actions"]
        contact_declared = bool(reply.get("contact_declared"))
        if db.get_total_message_count(conv_id) == wrote_before:
            # 模型一个字都没给（54 轮试玩里出现过一次空回复）：再要一次，
            # 明确要一句最短的话或一个动作，别让玩家对着空气等
            retry_messages = list(context_messages) + [{
                "role": "user",
                "content": system_text.RETRY_HINT,
            }]
            retry_full = ""
            for chunk in _rewrite_stream(
                    deepseek.chat_stream(retry_messages, system_prompt,
                                         api_key_override=api_key), rewrite):
                retry_full += chunk
                yield _sse({"type": "chunk", "content": chunk})
            retry_world = _observe_world(conv_id, retry_full, yuxia_loc, co_located,
                                         now_minutes, api_key)
            retry = _persist_reply(conv_id, retry_full, can_speak, yuxia_loc,
                                   now_minutes, channel, allow_actions=co_located,
                                   max_actions=4 if heat >= 2 else (3 if heat == 1 else 2),
                                   action_limit=32 if heat >= 2 else 24, heat=heat,
                                   sidecar=retry_world)
            actions = retry["actions"] or actions
            if retry.get("contact_declared"):
                contact_declared = True
            if retry.get("phone"):
                reply["phone"] = retry["phone"]
        # v8.3：接触不再要求她每轮自报；v8.5 起通常由记录员给出，记录员没给/坏了
        # 时才用一次很小的判定兜底（不扫关键词，也不让她填表）。
        # 结果供随机事件门控与下一轮用。
        if co_located and not contact_declared:
            try:
                intimacy.classify(db, conv_id, deepseek, api_key, now_minutes)
            except Exception as e:
                print(f"[接触判定] 回复后补判跳过: {e}")
        # 她说「我去问问妈妈」时，让妈妈真的回一条（只在模型没自己写出说话人时补）
        if not any((p.get("speaker") or "") for p in reply.get("phone") or []):
            spoken_now = []
            for obj in _extract_json_objects(full) or []:
                for key in ("对白", "消息"):
                    if obj.get(key):
                        spoken_now.append(str(obj[key]))
            person, asked = _contact_followup(db, conv_id, spoken_now)
            if person:
                contact_text = npc.phone_reply(db, conv_id, person, asked, deepseek,
                                               api_key=api_key,
                                               story_minutes=now_minutes)
                if contact_text:
                    yield _sse({"type": "npc_phone",
                                "name": person.get("name") or "对方",
                                "content": contact_text})
        # v9.0：心里还搁着事时，每轮多看一眼——认真道歉/说开就关掉，气消一点就降强度，
        # 不用等攒满 3 条玩家消息才处理（和好不该延迟好几轮）。
        if life.open_tensions(db, conv_id):
            try:
                added = life.extract(db, conv_id, deepseek, now_minutes,
                                     api_key=api_key, force=True)
                if added:
                    yield _sse({"type": "life_notes", "added": added})
            except Exception as e:
                print(f"[和好判定] 跳过: {e}")
        # 她的「动作」要当场推给前端：只落库的话，手机 App 不重开界面就一条也看不到
        for act in actions or []:
            yield _sse({"type": "yuxia_action", "content": act})
        try:
            runtime.mark_chat(conv_id, False)
        except Exception:
            pass
        yield _sse({"type": "done", "conv_id": conv_id, "msg_count": msg_count,
                    "is_push_cmd": is_push_cmd, "channel": channel,
                    "co_located": co_located, "story_time": story_time})

    return Response(generate(), mimetype="text/event-stream")


_ASK_CONTACT_RE = re.compile(r"(问问|问一下|问一声|去问|问过|找.{0,4}问)")


def _contact_followup(db, conv_id, texts):
    """她这一轮说「去问问妈妈」时，把妈妈真的叫出来回一句

    模型不一定每轮都按 `说话人` 的格式写别人的消息；这里做一个确定性的兜底：
    她说要去问某个**已登记的联系人**，就用那句话去要一条对方的回复。
    返回 (联系人, 用来问的那句话) 或 (None, "")。
    """
    joined = " ".join(t for t in texts if t).strip()
    if not joined or not _ASK_CONTACT_RE.search(joined):
        return None, ""
    try:
        contacts = npc.phone_contacts(db, conv_id)
    except Exception:
        contacts = []
    for person in contacts:
        keys = [person.get("name") or "", person.get("role") or ""]
        if any(k and k in joined for k in keys):
            return person, joined[-120:]
    return None, ""


def _recent_spoken(db, conv_id, limit=4):
    """她最近说过的几句（当面存的是她输出的 JSON，手机是纯文本）"""
    out = []
    try:
        rows = [m for m in db.get_messages(conv_id) if m["role"] == "assistant"]
    except Exception:
        return out
    for row in rows[-limit * 4:]:
        channel = row.get("channel")
        content = (row.get("content") or "").strip()
        if channel == CHAT_CHANNEL:
            try:
                obj = json.loads(content)
            except Exception:
                continue
            for key in ("对白", "消息"):
                if obj.get(key):
                    out.extend(_bubble_parts(str(obj[key])))
        elif channel == PHONE_CHANNEL:
            # 手机里第三人（妈妈这类）发来的话不是她说的，别拿去算"重复"
            if row.get("speaker"):
                continue
            out.append(content)
    return out[-limit:]


def _observe_world(conv_id, raw_reply, yuxia_loc, co_located, now_minutes, api_key):
    """v8.5：让记录员看这一轮新发生的事；任何失败都返回 {}，不拦主回复。"""
    raw = (raw_reply or "").strip()
    if not raw or raw.startswith(("[生成失败", "API 错误", "错误:")):
        return {}
    try:
        return world_recorder.observe(db, conv_id, deepseek, raw, yuxia_loc,
                                      co_located, now_minutes, api_key=api_key)
    except Exception as e:
        print(f"[世界记录] 跳过: {e}")
        return {}


def _merge_sidecar(objects, sidecar):
    """把记录员读到的世界变化合进这一轮的 JSON 对象。

    - 她自己已经写了的字段（旧格式/显式声明）优先，记录员不覆盖；
    - `说话人` 贴到这一轮没有标明说话人的手机消息上；
    - `对谁` 贴到没有标明对象的动作上（异地时这些动作会被丢掉）；
    - 其余（道具/物件/人物/接触/状态）作为最后一条只带字段的对象交给落库逻辑。
    """
    if not sidecar:
        return objects
    objects = list(objects or [])
    declared = set()
    for obj in objects:
        if not isinstance(obj, dict):
            continue
        for key in _OBSERVER_FIELDS:
            if obj.get(key) not in (None, "", []):
                declared.add(key)
    fields = {k: sidecar.get(k) for k in _OBSERVER_FIELDS
              if k not in declared and sidecar.get(k) not in (None, "", [])}
    if not fields:
        return objects
    if fields.get("说话人"):
        for obj in objects:
            if isinstance(obj, dict) and obj.get("消息") and not obj.get("说话人"):
                obj["说话人"] = fields["说话人"]
    if fields.get("对谁"):
        for obj in objects:
            if isinstance(obj, dict) and obj.get("动作") and not obj.get("对谁"):
                obj["对谁"] = fields["对谁"]
    extra = {k: fields[k] for k in ("道具", "物件", "人物", "接触", "状态")
             if k in fields}
    if extra:
        objects.append(extra)
    return objects


def _apply_meta(conv_id, obj, yuxia_loc, allow_actions, heat, now_minutes, out):
    """落地一条对象里的实体 / 接触 / 状态声明；返回实体处理结果（含 speaker）。"""
    meta = entities.apply_reply(db, conv_id, obj, yuxia_loc,
                                allow_people=heat < 2)
    # 接触声明（旧格式/记录员读到的）：随机事件门控读它。
    # 异地时只能是 0，不认「隔着手机亲密」这种声明。
    if allow_actions and obj.get("接触") is not None:
        if intimacy.record(db, conv_id, obj.get("接触"), now_minutes) is not None:
            out["contact_declared"] = True
    state_engine.apply_reply(db, conv_id, obj)
    return meta


def _persist_reply(conv_id, full, can_speak, yuxia_loc, now_minutes, channel=CHAT_CHANNEL,
                   allow_actions=True, max_actions=MAX_ACTIONS_PER_REPLY,
                   action_limit=24, heat=0, sidecar=None):
    """把模型输出拆成 对白/表情包（当面）与 消息（手机）分别落库

    `max_actions` / `action_limit`：贴在一起的时候放宽——她的反应本来就该多几条，
    不会被「一轮最多两条动作」的常规上限砍掉。
    `heat >= 2` 时不接受新的真人进了房间（电话联系人除外）。
    `sidecar`：世界记录员读到的 `接触`/`道具`/`物件`/`人物`/`说话人`/`对谁`/`状态`；
    她显式写了的字段优先，记录员只补缺。
    返回 {"actions": [...], "phone": [...], "contact_declared": bool}：
    调用方可以把这一轮的动作和「不是她发的」手机消息立刻推给前端。
    """
    clean = (full or "").strip()
    out = {"actions": [], "phone": [], "contact_declared": False}
    if not clean:
        return out

    objects = _extract_json_objects(clean)
    if not objects:
        # 中文引号当 JSON 引号用：掰回英文引号再试一次
        objects = _extract_json_objects(_normalize_quotes(clean))
    if not objects:
        # 模型没按 JSON 输出（或报错）：**按行拆开**再存。
        # 以前整段原样存成一条纯文本，历史里就全是纯文本，模型越聊越不回 JSON；
        # 现在把每一行包成一条「对白」（手机通道则是多条消息），结构不丢。
        fallback_channel = PHONE_CHANNEL if not can_speak else channel
        parts = [_strip_speaker(p) for p in re.split(r"[\r\n]+", clean)]
        parts = [p for p in parts if p]
        if not parts:
            return out
        is_error = parts[0].startswith(("API 错误", "错误:", "无法连接", "[生成失败"))
        for part in parts[:4]:
            if can_speak:
                db.add_message(conv_id, "assistant",
                               json.dumps({"对白": part}, ensure_ascii=False),
                               channel=CHAT_CHANNEL, scene=yuxia_loc,
                               story_minutes=now_minutes)
            else:
                db.add_message(conv_id, "assistant", part,
                               channel=fallback_channel, scene=yuxia_loc,
                               story_minutes=now_minutes)
                out["phone"].append({"speaker": "", "text": part})
        db.set_last_yuxia_at(conv_id, time.time(), fallback_channel)
        # 纯文本回复没有 JSON 可挂：记录员读到的实体/接触/状态仍然要落地
        if sidecar:
            meta_obj = {k: sidecar.get(k) for k in ("道具", "物件", "人物", "接触", "状态")
                        if sidecar.get(k) not in (None, "", [])}
            if meta_obj:
                _apply_meta(conv_id, meta_obj, yuxia_loc, allow_actions, heat,
                            now_minutes, out)
        return out

    objects = _merge_sidecar(objects, sidecar)
    speech, stickers_used, phone_msgs, actions = [], [], [], []
    mood = ""
    for obj in objects:
        # 这一条里声明的物件 / 人物先落地：下文提到它们时就是同一件东西、同一个人
        meta = _apply_meta(conv_id, obj, yuxia_loc, allow_actions, heat,
                           now_minutes, out)
        speaker = meta.get("speaker") or ""
        if obj.get("对白"):
            # 她的多个短句要分开一条条发：按句号切成几个气泡，太长的再按逗号拆。
            # 异地时先收着，下面统一转成手机消息发出去（以前这里带着 can_speak 判断，
            # 于是异地模型偶尔给了「对白」就整句丢掉，还会白白触发一次"空回复"重试）
            speech.extend(_bubble_parts(_strip_speaker(str(obj["对白"]))))
        if obj.get("动作") and len(actions) < max_actions:
            # 她可以用动作代替说话：动作走旁白通道，不进对话框。
            # 一轮最多两条：动作堆多了会盖过对白。
            # 异地时：标明「对谁=青梅」的动作不成立（这一刻碰不到对方）——
            # 这个标记可能来自她自己的旧格式声明，也可能来自世界记录员的判断；
            # 其余动作照收——她在自己那边做事，不需要用词表拦。
            # 注意同一条 JSON 里可能还有消息，不能因为丢掉动作就整条跳过。
            target = str(obj.get("对谁") or "").strip()
            reachable = allow_actions or target not in _ACTION_TARGETS
            if reachable:
                for piece in _bubble_parts(_strip_speaker(str(obj["动作"])),
                                           limit=action_limit,
                                           max_parts=max_actions - len(actions)):
                    # 她是女生、青梅也是女生：模型偶尔把动作里的「她」写成「他」，
                    # 落库前统一掰回来（其他/他们这类词不动，见 core.pronoun）。
                    piece = pronoun.fix(piece)
                    actions.append(piece)
        if obj.get("表情包"):
            stickers_used.append(str(obj["表情包"]).strip())
        if obj.get("消息"):
            raw_msg = str(obj["消息"])
            if speaker:
                entities.ensure_speaker(db, conv_id, speaker, location=yuxia_loc)
                # 她按人设写成「妈妈：到楼下了」；说话人已经单独登记，正文里就不带前缀
                raw_msg = re.sub(rf"^\s*{re.escape(speaker)}\s*[:：]\s*", "", raw_msg)
            for part in _bubble_parts(_strip_speaker(raw_msg), limit=40):
                phone_msgs.append((part, speaker))
        if not mood and obj.get("心情"):
            mood = str(obj.get("心情")).strip()[:8]

    # 心情只影响界面头像；不在白名单里的（模型偶尔会发明"担心"这类）丢掉，沿用上一次
    if mood and mood not in MOOD_FACES:
        mood = ""
    if mood:
        try:
            db.set_yuxia_mood(conv_id, mood)
        except Exception:
            pass

    # 异地时她只有「消息」通道：模型偶尔还是会给「对白」，别丢掉，转成消息发出来
    if not can_speak and speech:
        phone_msgs.extend((p, "") for p in speech)
        speech = []
    if can_speak and speech:
        # 把刚说过的话原样再说一遍，看起来像卡住了：整句重复的直接丢掉。
        # 全被丢掉时下面会因为"一条也没写"触发一次重答，她会换个说法。
        recent = _recent_spoken(db, conv_id)
        speech = [p for p in speech if not (len(p) >= 4 and p in recent)]
    # 异地时对白没人看：把「对白」也当消息处理（上面已经转过了）
    if speech or stickers_used:
        # 每条对白单独存一条消息（一次说几句本来就该是几条 JSON），
        # 这样节奏是短的，前端也是分开的气泡
        first = True
        for part in speech:
            payload = {"对白": part}
            if first and stickers_used:
                payload["表情包"] = ",".join(stickers_used)
            if first and mood:
                payload["心情"] = mood
            db.add_message(conv_id, "assistant", json.dumps(payload, ensure_ascii=False),
                           channel=CHAT_CHANNEL, scene=yuxia_loc,
                           story_minutes=now_minutes)
            first = False
        if stickers_used and not speech:
            payload = {"表情包": ",".join(stickers_used)}
            if mood:
                payload["心情"] = mood
            db.add_message(conv_id, "assistant", json.dumps(payload, ensure_ascii=False),
                           channel=CHAT_CHANNEL, scene=yuxia_loc,
                           story_minutes=now_minutes)

    for msg, speaker in phone_msgs:
        db.add_message(conv_id, "assistant", msg, channel=PHONE_CHANNEL, scene=yuxia_loc,
                       story_minutes=now_minutes, speaker=speaker)
        out["phone"].append({"speaker": speaker, "text": msg})

    # 她的动作：写进独立的 action 通道（前端渲染成斜体旁白），不进对话框。
    # 以前和「神态」共用 state 通道，而前端对 state 只保留最后一条，
    # 于是动作写进库里却几乎看不到——尤其手机 App。
    for act in actions:
        # 动作带时间：它不是一句台词，而是「第几分钟做了什么」的一件事
        db.add_message(conv_id, "assistant", act, channel="action", scene=yuxia_loc,
                       story_minutes=now_minutes)

    # 记下她这次说话的通道与时刻：手机消息要给玩家更多时间，别转头就开始干活
    if phone_msgs:
        db.set_last_yuxia_at(conv_id, time.time(), PHONE_CHANNEL)
    elif speech or stickers_used or actions:
        db.set_last_yuxia_at(conv_id, time.time(), CHAT_CHANNEL)

    out["actions"] = actions
    return out


# ──────────────────────────────────────────────
# 场景 / 地点 / 手机
# ──────────────────────────────────────────────

@chat_bp.route("/api/scene/<conv_id>", methods=["GET"])
@require_auth
def get_scene(conv_id):
    denied = ensure_conversation_owner(db, conv_id, request.user_id)
    if denied:
        return denied
    # v8.1：打开界面时如果跨了日程时段，她可能已经按今天的安排去了别处
    try:
        life_tick.sync_for_request(db, conv_id, time_keeper.init_clock(db, conv_id))
    except Exception as e:
        print(f"[生活轨道] 场景同步跳过: {e}")
    # v19：打开界面/刷新场景不再更新 last_seen。以前一进页面就 touch，
    # 接着 /api/chat 再算「你离开了多久」时 gap 已被清零，离线结算永远不发生。
    # last_seen 只由「用户真的开口」（/api/chat）与离线结算推进。
    return jsonify(_scene_payload(conv_id, request_api_key()))


@chat_bp.route("/api/move/<conv_id>", methods=["POST"])
@require_auth
def move(conv_id):
    denied = ensure_conversation_owner(db, conv_id, request.user_id)
    if denied:
        return denied

    data = request.get_json(silent=True) or {}
    who = (data.get("who") or "player").strip()
    target = (data.get("location") or "").strip()
    if not target:
        return jsonify({"error": "缺少目标地点"}), 400
    if who not in ("player", "yuxia", "both"):
        who = "player"

    from_yuxia = db.get_current_location(conv_id)
    from_player = db.get_player_location(conv_id)

    # 她正在上课的教室，玩家进不去（摸鱼可以发消息，但不能推门进去）
    if who in ("player", "both") and SCHEDULE_ENABLED:
        try:
            now_here = time_keeper.init_clock(db, conv_id)
            allowed, why = schedule.player_may_enter(
                db, conv_id, target, now_here, deepseek, request_api_key())
            if not allowed:
                return jsonify({"error": f"进不去：{why}"}), 400
        except Exception:
            pass

    # 一起过去：只有两人在同一个地方时才谈得上"一起走"
    if who == "both":
        if not _co_located(conv_id):
            return jsonify({"error": "你们不在同一个地方，没法一起过去"}), 400
        name, created = locations.switch_both(db, conv_id, target)
        if not name:
            return jsonify({"error": "地点名不合法"}), 400
        _log_move(conv_id, "both", from_yuxia, name, created)
        try:
            life_tick.mark_current_block(db, conv_id, time_keeper.init_clock(db, conv_id))
        except Exception:
            pass
        payload = _scene_payload(conv_id, request_api_key())
        payload["created"] = created
        payload["together"] = True
        payload["who"] = who
        payload["from_location"] = from_yuxia
        payload["from_player_location"] = from_player
        payload["events"] = _event_feed(conv_id, db.get_life_events(conv_id, limit=50))
        return jsonify(payload)

    name, created = locations.resolve(db, conv_id, target)
    if not name:
        return jsonify({"error": "地点名不合法"}), 400

    if who == "yuxia":
        locations.switch(db, conv_id, name)
    else:
        db.set_player_location(conv_id, name)

    _log_move(conv_id, who, from_yuxia if who == "yuxia" else from_player, name, created)
    if who == "yuxia":
        # 手动把她放到别处：这一档日程不再把她拉回去，下个时段再跟安排
        try:
            life_tick.mark_current_block(db, conv_id, time_keeper.init_clock(db, conv_id))
        except Exception:
            pass

    payload = _scene_payload(conv_id, request_api_key())
    payload["created"] = created
    payload["together"] = False
    payload["who"] = who
    payload["from_location"] = from_yuxia
    payload["from_player_location"] = from_player
    # 转场事件也回传一份：近况面板要立刻能看到，不必等下一轮
    payload["events"] = _event_feed(conv_id, db.get_life_events(conv_id, limit=50))
    return jsonify(payload)


@chat_bp.route("/api/phone/<conv_id>", methods=["GET"])
@require_auth
def get_phone(conv_id):
    denied = ensure_conversation_owner(db, conv_id, request.user_id)
    if denied:
        return denied
    return jsonify({
        "messages": db.get_phone_messages(conv_id),
        "unread": db.get_phone_unread(conv_id),
        "co_located": _co_located(conv_id),
    })


@chat_bp.route("/api/phone/read/<conv_id>", methods=["POST"])
@require_auth
def phone_read(conv_id):
    denied = ensure_conversation_owner(db, conv_id, request.user_id)
    if denied:
        return denied
    db.mark_phone_read(conv_id)
    return jsonify({"success": True, "unread": 0})


# ──────────────────────────────────────────────
# 动态 NPC（煎饼摊老板这类）
# ──────────────────────────────────────────────

@chat_bp.route("/api/npcs/<conv_id>", methods=["GET"])
@require_auth
def list_npcs(conv_id):
    denied = ensure_conversation_owner(db, conv_id, request.user_id)
    if denied:
        return denied
    return jsonify({"npcs": db.get_npcs(conv_id),
                    "gone": db.get_npcs(conv_id, status="gone")})


@chat_bp.route("/api/npcs/<conv_id>", methods=["POST"])
@require_auth
def create_npc(conv_id):
    """手动放一个 NPC 进来（也可以靠玩家喊"老板"自动生成）"""
    denied = ensure_conversation_owner(db, conv_id, request.user_id)
    if denied:
        return denied

    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()[:12]
    if not name:
        return jsonify({"error": "缺少名字"}), 400
    if db.count_npcs(conv_id) >= NPC_CAP:
        return jsonify({"error": f"NPC 数量已达上限（{NPC_CAP}）"}), 400

    role = (data.get("role") or "").strip()[:12]
    location = (data.get("location") or "").strip()[:20] or db.get_player_location(conv_id)
    persona = (data.get("persona") or "").strip()[:120] or f"{location}的{role or '路人'}"
    npc_id = db.add_npc(conv_id, name, role, location, persona)
    return jsonify({"npc": db.get_npc(npc_id)})


@chat_bp.route("/api/npcs/<conv_id>/<int:npc_id>/dismiss", methods=["POST"])
@require_auth
def dismiss_npc(conv_id, npc_id):
    """让某个 NPC 退场（变成 gone，不再出现在现场）"""
    denied = ensure_conversation_owner(db, conv_id, request.user_id)
    if denied:
        return denied
    npc_row = db.get_npc(npc_id)
    if not npc_row or npc_row["conversation_id"] != conv_id:
        return jsonify({"error": "NPC 不存在"}), 404
    db.set_npc_status(npc_id, "gone")
    return jsonify({"success": True, "npcs": db.get_npcs(conv_id)})


@chat_bp.route("/api/time/<conv_id>", methods=["POST"])
@require_auth
def adjust_time(conv_id):
    """手动拨时间（前端像原神那样拖表盘）。

    只允许往前走：给的是"几点几分"，就取今天或明天最近的那一次；
    也可以直接给 minutes（绝对分钟数）。拨完记一条 time_advance 事件，
    尤夏下一轮就能从「最近发生的事」里看到天色变了。
    """
    denied = ensure_conversation_owner(db, conv_id, request.user_id)
    if denied:
        return denied

    if not TIME_MANUAL_SET:
        # 时间锚定真实世界之后不再允许手动拨：只剩自然流逝
        return jsonify({"error": "时间已改为跟随真实世界，不能再手动拨动"}), 400

    data = request.get_json(silent=True) or {}
    now = time_keeper.init_clock(db, conv_id)
    day_start = (now // 1440) * 1440

    target = None
    if data.get("minutes") is not None:
        try:
            target = int(data["minutes"])
        except (TypeError, ValueError):
            target = None
    elif data.get("hour") is not None:
        try:
            hour = max(0, min(23, int(data.get("hour"))))
            minute = max(0, min(59, int(data.get("minute") or 0)))
        except (TypeError, ValueError):
            return jsonify({"error": "时间格式不对"}), 400
        target = day_start + hour * 60 + minute
        if target <= now:          # 只往前走：今天这个点已经过了就顺延到明天
            target += 1440
    if target is None:
        return jsonify({"error": "缺少时间"}), 400

    # 上限：一次最多拨三天，避免不小心滑到很远的未来
    if target <= now:
        return jsonify({"error": "时间只能往后拨"}), 400
    if target - now > 3 * 1440:
        return jsonify({"error": "一次最多往后拨三天"}), 400

    before = clock.format_time(now)
    db.set_story_minutes(conv_id, target)
    after = clock.format_time(target)
    db.add_event(conv_id, "time_advance", f"时间被拨到了{after}",
                 f"青梅把时间从{before}拨到了{after}。", "active",
                 story_time=after)

    # 新的时段要有对应的环境描写
    try:
        yuxia_loc = db.get_current_location(conv_id)
        player_loc = db.get_player_location(conv_id)
        scenes.ensure_description(db, conv_id, yuxia_loc, target, deepseek,
                                  request_api_key(), background=True)
        if player_loc != yuxia_loc:
            scenes.ensure_description(db, conv_id, player_loc, target, deepseek,
                                      request_api_key(), background=True)
    except Exception as e:
        print(f"[时间] 场景预热失败: {e}")

    payload = _scene_payload(conv_id, request_api_key())
    payload["delta_minutes"] = target - now
    payload["from"] = before
    payload["to"] = after
    return jsonify(payload)


@chat_bp.route("/api/speed/<conv_id>", methods=["POST"])
@require_auth
def set_speed(conv_id):
    """行动速度（1 慢 … 5 快）。

    等待期仍然是动态的（FIRST × GROWTH^n），速度只是整体乘一个系数；
    任何速度下最多等 20 秒（`AUTONOMY_WAIT_MAX_SECONDS`）。
    """
    denied = ensure_conversation_owner(db, conv_id, request.user_id)
    if denied:
        return denied

    data = request.get_json(silent=True) or {}
    try:
        speed = int(data.get("speed", AUTONOMY_SPEED_DEFAULT))
    except (TypeError, ValueError):
        return jsonify({"error": "速度必须是数字"}), 400
    speed = max(AUTONOMY_SPEED_MIN, min(AUTONOMY_SPEED_MAX, speed))
    db.set_speed(conv_id, speed)
    return jsonify({"speed": speed,
                    "min": AUTONOMY_SPEED_MIN, "max": AUTONOMY_SPEED_MAX})


@chat_bp.route("/api/pause/<conv_id>", methods=["POST"])
@require_auth
def pause_auto(conv_id):
    """暂停 / 继续自动推进：她不自主开口、不自己做事，随机事件与世界引擎也停转。

    普通对话不受影响——暂停只是让"世界别自己动"。
    """
    denied = ensure_conversation_owner(db, conv_id, request.user_id)
    if denied:
        return denied

    data = request.get_json(silent=True) or {}
    paused = bool(data.get("paused", True))
    db.set_paused(conv_id, paused)
    return jsonify({"paused": paused})


@chat_bp.route("/api/idle/<conv_id>", methods=["POST"])
@require_auth
def idle(conv_id):
    """玩家长时间没说话时，给尤夏一次自主行动机会"""
    denied = ensure_conversation_owner(db, conv_id, request.user_id)
    if denied:
        return denied

    if db.is_paused(conv_id):
        return jsonify({"acted": False, "paused": True,
                        "unread": db.get_phone_unread(conv_id)})

    try:
        runtime.touch_client(conv_id)
    except Exception:
        pass
    api_key = request_api_key()
    now = time_keeper.init_clock(db, conv_id)
    # v8.1：跨了日程时段就先让她走到该在的地方；然后再结算离开期间、再考虑主动说话。
    sched_move = None
    try:
        sched_move = life_tick.sync_for_request(db, conv_id, now)
    except Exception as e:
        print(f"[生活轨道] idle 同步跳过: {e}")
    # 你不在的时候她照样过：按日程段结算这段时间，顺便把她发的消息落库。
    # 先算 gap、再结算、最后才推进 presence（顺序反了 gap 会变 0，永远不结算）。
    # 无论结算出几条消息，这一大段都算交代过了，别每 20 秒重试一次模型。
    try:
        gap_before = offline.gap_minutes(db, conv_id, now)
        offline.settle(db, conv_id, deepseek, now, api_key=api_key)
        if gap_before >= OFFLINE_SETTLE_MIN_MINUTES:
            db.touch_last_seen(conv_id)
    except Exception as e:
        print(f"[离线] 后台结算跳过: {e}")
    # v10.0：结算完再让她的日计划事项到点兑现、过完的日子收尾，
    # 这样「今天/昨天」的小结能包含离线期间她发过的消息与发生的事。
    try:
        can_llm = bool(api_key or getattr(deepseek, "api_key", "")
                       or getattr(deepseek, "_default_api_key", ""))
        life_engine.advance(db, conv_id, now, deepseek=deepseek, api_key=api_key,
                            allow_llm=can_llm, ensure_schedule=True)
    except Exception as e:
        print(f"[生活值守] idle 推进跳过: {e}")
    # 事件带来的状态（忙碌/感冒/发烧）会自然过期；到点睡、天亮迷糊也在这里对齐
    state_engine.expire(db, conv_id, now)
    state_engine.apply_rules(db, conv_id, now)

    try:
        msg_count = db.get_message_count(conv_id)
    except Exception:
        msg_count = 0

    # 不再传缓存的情境叙述：自主行动的提示词自己现取事实（时间/地点/日程/记忆/事件）。
    acted = autonomy.maybe_act(db, conv_id, deepseek, now, "",
                               api_key=api_key, msg_count=msg_count, idle=True)
    sched_moved = bool(sched_move and sched_move.get("moved"))
    if not acted and sched_moved:
        # 她按今天的安排去了别处：当成一次「她自己动了」，前端会更新场景并播一句
        acted = {"action": "move", "text": "", "channel": "",
                 "location": sched_move["to"], "visible": True, "scheduled": True}
    now_after = time_keeper.init_clock(db, conv_id)
    try:
        idle_start = db.get_life_start_date(conv_id)
    except Exception:
        idle_start = ""
    payload = {"acted": bool(acted), "action": (acted or {}).get("action"),
               "text": (acted or {}).get("text", ""),
               "channel": (acted or {}).get("channel", ""),
               "location": (acted or {}).get("location", ""),
               "visible": (acted or {}).get("visible", True),
               "scheduled": bool((acted or {}).get("scheduled") or sched_moved),
               # 时钟一直在走：哪怕她这次什么都没做，客户端也要拿到最新时间
               "story_time": clock.format_time(now_after),
               "wall_time": clock.format_wall_time(now_after, idle_start),
               "life_start_date": idle_start,
               "story_minutes": now_after,
               "sync_at": time.time(),
               "unread": db.get_phone_unread(conv_id)}
    if acted and acted.get("action") in ("move", "lead"):
        payload["scene"] = _scene_payload(conv_id, api_key)
    elif sched_moved:
        # 日程搬了人 + 她同时说了句话：也把新场景回传，别让位置标签停在旧地方
        payload["scene"] = _scene_payload(conv_id, api_key)
    if acted and acted.get("action") == "act":
        payload["events"] = _event_feed(conv_id, db.get_life_events(conv_id, limit=50))
    return jsonify(payload)


# ──────────────────────────────────────────────
# 异步世界引擎（时间观察者 / 随机事件 / 事件总结 / 反思 / 自主行动）
# ──────────────────────────────────────────────

@chat_bp.route("/api/atmosphere/<conv_id>", methods=["POST"])
@require_auth
def atmosphere(conv_id):
    denied = ensure_conversation_owner(db, conv_id, request.user_id)
    if denied:
        return denied

    data = request.get_json(silent=True) or {}
    is_push_cmd = data.get("is_push_cmd", False)
    msg_count = data.get("msg_count", 0)
    try:
        runtime.touch_client(conv_id)
    except Exception:
        pass
    api_key = request_api_key()

    def generate():
        yield _sse({"type": "start"})
        # 暂停时不推进世界：没有随机事件、没有时间观察、没有自主行动
        if db.is_paused(conv_id):
            yield _sse({"type": "done", "paused": True})
            return
        all_messages = db.get_messages(conv_id)
        now = time_keeper.init_clock(db, conv_id)

        # v8.1：跨时段了就先让她走到今天的安排上（在一起/手动带走过的不动）
        try:
            sched_move = life_tick.sync_for_request(db, conv_id, now)
        except Exception as e:
            print(f"[生活轨道] atmosphere 同步跳过: {e}")
            sched_move = None
        if sched_move and sched_move.get("moved"):
            yield _sse({"type": "scene_changed",
                        "scene": _scene_payload(conv_id, api_key)})
            yield _sse({"type": "autonomy", "action": "move", "scheduled": True,
                        "content": f"尤夏去了{sched_move['to']}",
                        "location": sched_move["to"]})

        if not is_push_cmd and time_keeper.should_observe(msg_count):
            recent = "\n".join(
                f"{'青梅' if m['role'] == 'user' else CHARACTER_NAME}"
                f"（{'手机' if m.get('channel') == 'phone' else '当面'}）：{m['content']}"
                for m in all_messages[-6:]
            )
            jump = time_keeper.observe(db, conv_id, deepseek, recent, api_key=api_key)
            if jump:
                now = time_keeper.init_clock(db, conv_id)
                try:
                    start_d = db.get_life_start_date(conv_id)
                except Exception:
                    start_d = ""
                yield _sse({"type": "story_time", "content": clock.format_time(now),
                            "wall_time": clock.format_wall_time(now, start_d),
                            "life_start_date": start_d,
                            "jump": jump["jump"], "reason": jump.get("reason", ""),
                            "from": jump["from"], "to": jump["to"]})

        if should_run_random_event(msg_count, is_push_cmd, db=db, conv_id=conv_id,
                                   now_minutes=now):
            yield _sse({"type": "event_organizing", "hint": "事件生成中..."})
            random_event = _run_random_event(conv_id, db, deepseek,
                                             now_minutes=now, api_key=api_key)
            if random_event:
                yield _sse({"type": "world_narration",
                            "content": random_event.get("description", ""),
                            "intensity": random_event.get("intensity", "low")})

        # v19：不再自动总结「故事进展」、不再写反思、不再让场景观察者/旁白替她行动。
        # 这一轮只做两件真实生活里会发生的事：
        # 1) 极少数时候有一点小插曲；2) 攒够了几句，回头记住你们之间要紧的事。
        try:
            added = life.extract(db, conv_id, deepseek, now, api_key=api_key)
            if added:
                yield _sse({"type": "life_notes", "added": added})
        except Exception as e:
            print(f"[生活记忆] 后台提炼跳过: {e}")

        acted = autonomy.maybe_act(db, conv_id, deepseek, now, "",
                                   api_key=api_key, msg_count=msg_count, idle=False)
        if acted:
            if acted["action"] == "move":
                yield _sse({"type": "scene_changed",
                            "scene": _scene_payload(conv_id, api_key)})
                yield _sse({"type": "autonomy", "action": "move",
                            "content": f"尤夏去了{acted['location']}"})
            elif acted["action"] == "lead":
                # 她拉着你一起换地方
                yield _sse({"type": "scene_changed",
                            "scene": _scene_payload(conv_id, api_key)})
                yield _sse({"type": "autonomy", "action": "lead",
                            "content": f"尤夏拉着你去了{acted['location']}"})
            elif acted["action"] == "act":
                # 她动手做了件事：同处一地时玩家看得见，异地时只在近况里留痕
                yield _sse({"type": "autonomy", "action": "act",
                            "content": acted["text"] if acted.get("visible") else "",
                            "visible": bool(acted.get("visible"))})
                yield _sse({"type": "event_update",
                            "events": _event_feed(conv_id, db.get_life_events(conv_id, limit=50)),
                            "has_push": False, "push_hint": ""})
            else:
                yield _sse({"type": "autonomy", "action": acted["action"],
                            "content": acted["text"], "channel": acted.get("channel", "")})
            # 自主行动也会推进故事时间（做事 2 分钟、说话 1 分钟），页面上的时钟要跟上
            try:
                now_after = time_keeper.init_clock(db, conv_id)
                try:
                    start_d = db.get_life_start_date(conv_id)
                except Exception:
                    start_d = ""
                yield _sse({"type": "story_time",
                            "content": clock.format_time(now_after),
                            "wall_time": clock.format_wall_time(now_after, start_d),
                            "life_start_date": start_d,
                            "minutes": now_after,
                            "sync_at": time.time()})
            except Exception:
                pass

        yield _sse({"type": "done"})

    return Response(generate(), mimetype="text/event-stream")


# ──────────────────────────────────────────────
# 表情包
# ──────────────────────────────────────────────

@chat_bp.route("/api/stickers/refresh", methods=["POST"])
@require_auth
def refresh_stickers():
    stats = stickers.refresh(db)
    stats["tagged_now"] = stickers.auto_tag_all(db)
    stats["embedded"] = stickers.rebuild_embeddings(db)
    return jsonify({"success": True, **stats})


@chat_bp.route("/api/stickers/match")
def match_sticker():
    intent = request.args.get("q", "")
    results = stickers.match(db, intent, top_k=int(request.args.get("k", 3)))
    return jsonify({
        "intent": intent,
        "matches": results,
        "fallback": all(m["score"] <= 0 for m in results) if results else True,
    })


@chat_bp.route("/api/stickers/stats")
def sticker_stats():
    return jsonify({
        "total": db.count_stickers(),
        "tagged": db.count_stickers(tagged_only=True),
        # 按「情绪桶」给（自由情绪词有 171 个，前端排不下也筛不动）
        "emotions": stickers.list_emotions(db),
    })


@chat_bp.route("/api/stickers/list", methods=["GET"])
@require_auth
def list_stickers():
    """表情包列表（手机/网页的选择面板都用它）"""
    try:
        limit = int(request.args.get("limit", 300))
    except (TypeError, ValueError):
        limit = 300
    try:
        offset = int(request.args.get("offset", 0))
    except (TypeError, ValueError):
        offset = 0
    data = stickers.list_for_picker(
        db, limit=max(1, min(limit, 500)), offset=max(0, offset),
        emotion=(request.args.get("emotion") or "").strip() or None)
    return jsonify(data)


@chat_bp.route("/api/stickers/upload", methods=["POST"])
@require_auth
def upload_stickers():
    """一次上传多张图片（手机相册多选），落盘即入库并自动打标"""
    files = request.files.getlist("files") or request.files.getlist("file")
    if not files:
        return jsonify({"error": "没有收到图片"}), 400

    batch = []
    for storage in files:
        try:
            batch.append((storage.filename or "image", storage.read()))
        except Exception as e:
            print(f"[表情包] 读取上传失败: {e}")
    if not batch:
        return jsonify({"error": "图片读取失败"}), 400

    result = stickers.save_uploads(
        db, batch, api_key=request_api_key(),
        max_files=STICKER_UPLOAD_MAX_FILES, max_mb=STICKER_UPLOAD_MAX_MB)
    result["success"] = True
    return jsonify(result)


# ──────────────────────────────────────────────
# 后台通知（原生 App 用）
# ──────────────────────────────────────────────

@chat_bp.route("/api/notify/pending", methods=["GET"])
@require_auth
def notify_pending():
    """返回 since_id 之后她发的消息，供 App 后台轮询发系统通知。

    ?conversation_id=xxx&since_id=123
    """
    conv_id = (request.args.get("conversation_id") or "").strip()
    denied = ensure_conversation_owner(db, conv_id, request.user_id)
    if denied:
        return denied
    try:
        since_id = int(request.args.get("since_id", 0))
    except (TypeError, ValueError):
        since_id = 0

    items = []
    last_id = since_id
    for row in db.get_messages(conv_id):
        mid = int(row.get("id") or 0)
        if mid <= since_id:
            continue
        last_id = max(last_id, mid)
        if row.get("role") != "assistant":
            continue
        channel = row.get("channel") or CHAT_CHANNEL
        if channel not in (CHAT_CHANNEL, PHONE_CHANNEL):
            continue
        text, sticker_url = _readable_reply(row.get("content") or "", channel)
        speaker = (row.get("speaker") or "").strip()
        if speaker:
            text = f"{speaker}：{text}"
        if not text and not sticker_url:
            continue
        items.append({
            "id": mid,
            "channel": channel,
            "speaker": speaker,
            "text": text,
            "sticker": sticker_url,
            "at": row.get("created_at") or "",
        })

    return jsonify({
        "conversation_id": conv_id,
        "since_id": since_id,
        "last_id": last_id,
        "messages": items[-10:],
        "unread": db.get_phone_unread(conv_id),
        "paused": db.is_paused(conv_id),
        "location": db.get_current_location(conv_id),
        "co_located": _co_located(conv_id),
    })


def _readable_reply(content, channel):
    """把她的一条输出拆成"能放进通知里的一句话" + 表情包图片地址"""
    raw = (content or "").strip()
    if channel == PHONE_CHANNEL:
        return _strip_speaker(raw), ""
    sticker_url = ""
    try:
        obj = json.loads(raw)
    except Exception:
        return raw, ""
    if not isinstance(obj, dict):
        return raw, ""
    speech = str(obj.get("对白") or "").strip()
    emotion = str(obj.get("表情包") or "").strip()
    if emotion:
        hit = stickers.match(db, emotion, top_k=1)
        if hit:
            sticker_url = hit[0]["url"]
    return speech, sticker_url


# ──────────────────────────────────────────────
# 导出会话（手机端调试用）
# ──────────────────────────────────────────────

def _message_line(row):
    """一条消息导出成一行人话：谁、在哪个通道、什么时间说了什么"""
    channel = row.get("channel") or CHAT_CHANNEL
    content = row.get("content") or ""
    who = "青梅" if row.get("role") == "user" else CHARACTER_NAME
    if channel == "npc":
        try:
            data = json.loads(content)
            who = data.get("name") or "路人"
            content = data.get("text") or content
        except Exception:
            pass
        channel = "当面"
    elif channel == PHONE_CHANNEL:
        speaker = (row.get("speaker") or "").strip()
        if speaker:
            who = speaker
        channel = "手机"
    elif channel == "action":
        who = ""
        channel = "动作"
    elif channel == "state":
        who = ""
        channel = "旁白"
    else:
        channel = "当面"
        if row.get("role") == "assistant" and content.lstrip().startswith("{"):
            try:
                obj = json.loads(content)
                content = str(obj.get("对白") or obj.get("消息") or "")
                if obj.get("表情包") and not content:
                    content = f"（表情包：{obj['表情包']}）"
            except Exception:
                pass
        if row.get("role") == "user" and content.lstrip().startswith("{"):
            try:
                obj = json.loads(content)
                if obj.get("表情包"):
                    content = f"（表情包：{obj.get('desc') or obj['表情包']}）"
            except Exception:
                pass
    minutes = int(row.get("story_minutes") or 0)
    stamp = clock.format_time(minutes) if minutes else (row.get("created_at") or "")
    head = f"[{stamp}] "
    if who:
        head += f"{who}（{channel}）："
    else:
        head += f"（{channel}）"
    return head + content.replace("\n", " ")


@chat_bp.route("/api/export/<conv_id>", methods=["GET"])
@require_auth
def export_conversation(conv_id):
    """把整段会话导成纯文本：手机上点一下就能把记录发出来调试"""
    denied = ensure_conversation_owner(db, conv_id, request.user_id)
    if denied:
        return denied
    try:
        now = time_keeper.init_clock(db, conv_id)
        loc = db.get_current_location(conv_id)
        player_loc = db.get_player_location(conv_id)
        lines = [
            f"{CHARACTER_NAME} · 会话导出",
            f"会话 ID：{conv_id}",
            f"导出时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            f"故事时间：{clock.format_time(now)}",
            "地点：" + (f"同在{loc}" if loc == player_loc else
                       f"尤夏在{loc}，青梅在{player_loc}"),
            "",
            "── 对话 ──",
        ]
        for row in db.get_messages(conv_id):
            lines.append(_message_line(row))
        events = db.get_life_events(conv_id, limit=60)
        if events:
            lines += ["", "── 最近发生的事 ──"]
            for ev in events:
                lines.append(f"[{ev.get('story_time') or '—'}] [{ev.get('event_type')}] "
                             f"{ev.get('title')}：{ev.get('description')}")
        notes = life.notes_payload(db, conv_id)
        if any(notes.get(k) for k in ("facts", "self", "threads", "moments",
                                      "tensions", "days")):
            lines += ["", "── 她记得的事 ──"]
            for text in notes.get("days") or []:
                lines.append(f"日子：{text}")
            for text in notes.get("self") or []:
                lines.append(f"尤夏自己：{text}")
            for text in notes.get("facts") or []:
                lines.append(f"青梅：{text}")
            for item in notes.get("threads") or []:
                flag = "（已做完）" if item.get("status") == "done" else ""
                lines.append(f"还没做完：{item.get('text')}{flag}")
            for text in notes.get("tensions") or []:
                lines.append(f"心里还搁着：{text}")
            for text in notes.get("moments") or []:
                lines.append(f"片段：{text}")
        try:
            people = db.get_npcs(conv_id)
        except Exception:
            people = []
        if people:
            lines += ["", "── 出场的人 ──"]
            for p in people:
                tag = "电话联系人" if p.get("phone") else (p.get("location") or "")
                lines.append(f"{p['name']}（{p.get('role') or '—'}，{tag}）")
        prop_items = props.items(db, conv_id, loc)
        if prop_items:
            lines += ["", f"── {loc}的物件 ──"]
            for it in prop_items:
                lines.append(f"{it['name']}：{it.get('state') or '—'}")
    except Exception as e:
        print(f"[导出] 失败: {e}")
        return jsonify({"error": "导出失败"}), 500

    body = "\ufeff" + "\n".join(lines) + "\n"
    filename = f"yuxia-{conv_id}.txt"
    return Response(body, mimetype="text/plain; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})

