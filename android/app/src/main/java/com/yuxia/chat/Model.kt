package com.yuxia.chat

import org.json.JSONArray
import org.json.JSONObject
import java.time.LocalDate

data class ConvBrief(val id: String, val title: String, val updatedAt: String)

data class StickerItem(
    val path: String,
    val url: String,
    val emotion: String,
    val bucket: String = "",
    val caption: String,
)

/** 近况面板里的一条生活近况 */
data class EventItem(
    val id: Long,
    val type: String,
    val title: String,
    val desc: String,
    val status: String,
    val storyTime: String,
    /** 服务端补的真实日期标签，例如「12月15日 周二」；老数据为空 */
    val dayLabel: String = "",
) {
    /** 优先按真实日期分组；没有就退回 "第一天 07:03" → "第一天" */
    val day: String
        get() = dayLabel.ifBlank {
            Regex("第[^\\s]+天").find(storyTime)?.value ?: "未分组"
        }

    /** "第一天 07:03" → "07:03" */
    val clock: String
        get() = Regex("\\d{1,2}:\\d{2}").find(storyTime)?.value ?: ""
}

/** 她记着的事：还没做完的事、关于你的小事、最近留下的片段 */
data class LifeThread(val text: String, val status: String = "open")

data class LifeNotes(
    val facts: List<String> = emptyList(),
    val self: List<String> = emptyList(),
    val days: List<String> = emptyList(),
    val threads: List<LifeThread> = emptyList(),
    val moments: List<String> = emptyList(),
    val tensions: List<String> = emptyList(),
) {
    val openThreads: List<String>
        get() = threads.filter { it.status != "done" && it.status != "completed" }.map { it.text }

    val isEmpty: Boolean
        get() = facts.isEmpty() && self.isEmpty() && days.isEmpty() && openThreads.isEmpty()
            && moments.isEmpty() && tensions.isEmpty()
}

/** 聊天里的一行 */
sealed interface Entry {
    /** 我说的（图片贴纸时 text 为空） */
    data class Me(val text: String = "", val stickerUrl: String = "") : Entry

    /** 她当面说的 / 手机里发的 */
    data class Her(val text: String, val phone: Boolean = false,
                     val face: String = "") : Entry

    /** 她发的表情包 */
    data class HerSticker(val url: String) : Entry

    /** 日常里偶发的小事（小插曲、换地方） */
    data class Narration(val text: String) : Entry

    /** 玩家自己做的动作（「（青梅把窗关上。）」），不算近况 */
    data class PlayerAction(val text: String) : Entry

    /** 两人的动作神态描写 */
    data class StateDesc(val text: String) : Entry

    /** 她这一轮自己做的动作（模型给的「动作」字段），逐条按时间显示 */
    data class Action(val text: String) : Entry

    /** 现场 NPC 说的话 */
    data class Npc(val name: String, val text: String) : Entry

    /** 对话时间线里的真实时间分隔（隔了半小时以上/换天） */
    data class TimeDivider(val label: String) : Entry
}

object Model {

    /** 玩家发的图片消息：{"表情包": 路径, "url": 地址, "desc": 说明} */
    fun stickerUrlOf(content: String): String? {
        val raw = content.trim()
        if (!raw.startsWith("{")) return null
        val obj = runCatching { JSONObject(raw) }.getOrNull() ?: return null
        val sticker = obj.optString("表情包")
        val url = obj.optString("url")
        return if (sticker.isNotEmpty() && url.isNotEmpty()) url else null
    }

    /** 她的一条输出（当面通道存的是 JSON） */
    class Reply(
        val speeches: List<String>,
        val stickerEmotions: List<String>,
        val mood: String = "",
        /** 手机消息：文字 + 说话人（第三个人发的就有名字，她本人发的是空） */
        val phoneMessages: List<Pair<String, String>> = emptyList(),
    )

    /** 模型偶尔把"尤夏："也写进台词，显示前切掉（只剥开头一层） */
    private val SPEAKER_PREFIX = Regex("^\\s*(?:尤夏|青梅|她|我|对方|旁白)\\s*[:：]\\s*")

    // 心情 → 头像颜文字（和服务端 config.MOOD_FACES 一致）
    private val MOOD_FACES = mapOf(
        "平静" to "(ᗜ ‸ ᗜ)", "开心" to "(ᗜ ᴗ ᗜ)", "认真" to "(ᗜ ・ ᗜ)", "害羞" to "(ᗜ ﹏ ᗜ)",
        "放松" to "(ᗜ ω ᗜ)", "无语" to "(ᗜ _ ᗜ)", "惊讶" to "(ᗜ o ᗜ)", "不爽" to "(● ‸ ●)",
    )

    fun faceOf(mood: String?): String = MOOD_FACES[(mood ?: "").trim()] ?: ""

    fun stripSpeaker(text: String?): String =
        protectFace((text ?: "").replace(SPEAKER_PREFIX, "").trim())

    private val KAOMOJI_RE = Regex("[（(][^（()）]{0,16}[）)]")
    private val KAOMOJI_MARK = Regex("[ᗜ●￣ω‸・﹏_]")

    /** 颜文字里的空格换成不断行空格：气泡一窄，(ᗜ ‸ ᗜ) 会被折成两行 */
    fun protectFace(text: String): String =
        KAOMOJI_RE.replace(text) { m ->
            if (KAOMOJI_MARK.containsMatchIn(m.value)) m.value.replace(' ', '\u00A0') else m.value
        }

    fun parseReply(content: String): Reply {
        val raw = content.trim()
        if (!raw.startsWith("{")) {
            return Reply(splitBubbles(stripSpeaker(raw)).filter { it.isNotEmpty() }, emptyList())
        }
        val obj = runCatching { JSONObject(raw) }.getOrNull()
            ?: return Reply(listOf(stripSpeaker(raw)), emptyList())
        val speech = splitBubbles(obj.optString("对白"))
        val stickers = obj.optString("表情包")
            .split(",", "，").map { it.trim() }.filter { it.isNotEmpty() }
        val speaker = obj.optString("说话人").trim()
        val phone = splitBubbles(obj.optString("消息"), limit = 40, maxParts = 4)
            .map { it to speaker }
        return Reply(speech, stickers, phoneMessages = phone)
    }

    /** 一条回复拆成几个气泡：和服务端 _bubble_parts 同一套规则 */
    fun splitBubbles(text: String?, limit: Int = 24, maxParts: Int = 5): List<String> {
        val raw = (text ?: "").trim()
        if (raw.isEmpty()) return emptyList()
        val out = ArrayList<String>()
        val pushLong = { piece: String ->
            var rest = piece
            while (rest.length > limit) {
                out.add(rest.substring(0, limit))
                rest = rest.substring(limit)
            }
            if (rest.isNotEmpty()) out.add(rest)
        }
        raw.split(Regex("(?<=[。！？!?])")).forEach { part ->
            val seg = part.trim()
            if (seg.isEmpty()) return@forEach
            if (seg.length <= limit) {
                out.add(seg)
                return@forEach
            }
            var buf = ""
            seg.split(Regex("(?<=[，,、；;])")).forEach { s ->
                if (s.isEmpty()) return@forEach
                if (buf.length + s.length <= limit) {
                    buf += s
                    return@forEach
                }
                if (buf.isNotEmpty()) out.add(buf)
                buf = if (s.length <= limit) s else ""
                if (s.length > limit) pushLong(s)
            }
            if (buf.isNotEmpty()) out.add(buf)
        }
        return (if (out.isEmpty()) listOf(raw) else out).take(maxParts)
    }

    // 故事时间格式化：服务端输出「第N天 HH:MM」，界面上的钟跟着真实时间自己走
    private const val CN_DIGITS = "零一二三四五六七八九"

    fun cnNumber(n: Int): String {
        val v = n.coerceAtLeast(0)
        return when {
            v < 10 -> CN_DIGITS[v].toString()
            v < 20 -> "十" + if (v % 10 != 0) CN_DIGITS[v % 10].toString() else ""
            v < 100 -> CN_DIGITS[v / 10].toString() + "十" +
                if (v % 10 != 0) CN_DIGITS[v % 10].toString() else ""
            else -> v.toString()
        }
    }

    fun formatStoryMinutes(minutes: Int): String {
        val m = minutes.coerceAtLeast(0)
        val h = (m % 1440) / 60
        val mm = m % 60
        return "第${cnNumber(m / 1440 + 1)}天 " + String.format("%02d:%02d", h, mm)
    }

    /** 界面用的真实时间：生活起始日 + 故事分钟 →「12月15日 周二 16:53」 */
    fun formatWallMinutes(startDate: String, minutes: Int): String {
        val raw = startDate.trim().take(10)
        val base = runCatching { LocalDate.parse(raw) }.getOrNull()
            ?: return formatStoryMinutes(minutes)
        val m = minutes.coerceAtLeast(0)
        val d = base.plusDays((m / 1440).toLong())
        val week = "一二三四五六日"[d.dayOfWeek.value - 1]
        val h = (m % 1440) / 60
        val mm = m % 60
        return "${d.monthValue}月${d.dayOfMonth}日 周$week " + String.format("%02d:%02d", h, mm)
    }

    /** 按括号配对，从流式文本里取出已经完整的 JSON 对象 */
    fun extractJsonObjects(text: String): List<String> {
        val out = ArrayList<String>()
        var depth = 0
        var start = -1
        var inString = false
        var escaped = false
        text.forEachIndexed { index, ch ->
            if (inString) {
                when {
                    escaped -> escaped = false
                    ch == '\\' -> escaped = true
                    ch == '"' -> inString = false
                }
                return@forEachIndexed
            }
            when (ch) {
                '"' -> inString = true
                '{' -> {
                    if (depth == 0) start = index
                    depth++
                }
                '}' -> {
                    depth--
                    if (depth == 0 && start >= 0) {
                        out.add(text.substring(start, index + 1))
                        start = -1
                    }
                }
            }
        }
        return out
    }

    fun conversations(array: JSONArray): List<ConvBrief> {
        val out = ArrayList<ConvBrief>()
        for (i in 0 until array.length()) {
            val item = array.optJSONObject(i) ?: continue
            val id = item.optString("id")
            if (id.isEmpty()) continue
            val rawTitle = item.optString("title").ifBlank { "和尤夏的日子" }
            out.add(
                ConvBrief(
                    id = id,
                    title = if (rawTitle == "新对话") "新会话" else rawTitle,
                    updatedAt = item.optString("updated_at").ifBlank { item.optString("created_at") },
                )
            )
        }
        return out
    }

    fun stickers(obj: JSONObject): List<StickerItem> {
        val items = obj.optJSONArray("items") ?: return emptyList()
        val out = ArrayList<StickerItem>()
        for (i in 0 until items.length()) {
            val item = items.optJSONObject(i) ?: continue
            val url = item.optString("url")
            if (url.isEmpty()) continue
            out.add(
                StickerItem(
                    path = item.optString("path"),
                    url = url,
                    emotion = item.optString("emotion"),
                    bucket = item.optString("bucket").ifBlank { item.optString("emotion") },
                    caption = item.optString("caption"),
                )
            )
        }
        return out
    }

    /** 情绪词 → 图片地址（她输出的是情绪词，需要落到具体图片） */
    fun emotionIndex(stickers: List<StickerItem>): Map<String, String> {
        val map = HashMap<String, String>()
        for (s in stickers) {
            if (s.emotion.isNotEmpty() && !map.containsKey(s.emotion)) map[s.emotion] = s.url
        }
        return map
    }

    /** /api/events 或 /api/history 里的 life_notes：她记着的事 */
    fun lifeNotes(obj: JSONObject): LifeNotes {
        val notes = obj.optJSONObject("life_notes") ?: return LifeNotes()
        fun strings(key: String): List<String> {
            val arr = notes.optJSONArray(key) ?: return emptyList()
            val out = ArrayList<String>()
            for (i in 0 until arr.length()) {
                val text = arr.optString(i).trim()
                if (text.isNotEmpty()) out.add(text)
            }
            return out
        }
        val threads = ArrayList<LifeThread>()
        notes.optJSONArray("threads")?.let { arr ->
            for (i in 0 until arr.length()) {
                val item = arr.optJSONObject(i) ?: continue
                val text = item.optString("text").trim()
                if (text.isNotEmpty()) {
                    threads.add(LifeThread(text, item.optString("status").ifBlank { "open" }))
                }
            }
        }
        return LifeNotes(
            facts = strings("facts"),
            self = strings("self"),
            days = strings("days"),
            threads = threads,
            moments = strings("moments"),
            tensions = strings("tensions"),
        )
    }

    /** /api/events 或 /api/history 里的近况数组 */
    fun events(obj: JSONObject): List<EventItem> {
        val arr = obj.optJSONArray("events") ?: return emptyList()
        val out = ArrayList<EventItem>()
        for (i in 0 until arr.length()) {
            val e = arr.optJSONObject(i) ?: continue
            out.add(
                EventItem(
                    id = e.optLong("id"),
                    type = e.optString("event_type").ifBlank { "misc" },
                    title = e.optString("title"),
                    desc = e.optString("description"),
                    status = e.optString("status").ifBlank { "active" },
                    storyTime = e.optString("story_time"),
                    dayLabel = e.optString("day_label"),
                )
            )
        }
        return out
    }

    /** 按"第几天"分组（保持时间正序） */
    fun groupByDay(events: List<EventItem>): List<Pair<String, List<EventItem>>> {
        val order = ArrayList<String>()
        val groups = LinkedHashMap<String, MutableList<EventItem>>()
        for (e in events) {
            if (!groups.containsKey(e.day)) {
                groups[e.day] = ArrayList()
                order.add(e.day)
            }
            groups[e.day]!!.add(e)
        }
        return order.map { it to (groups[it] ?: emptyList()) }
    }
}
