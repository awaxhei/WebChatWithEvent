"""
ChatDB: 数据库初始化、迁移、CRUD 操作封装
"""
import os, sqlite3, time, uuid, hashlib, json
from datetime import datetime
from threading import Lock


# 数据库位置：电脑上默认项目目录下的 data/chat.db；
# 内嵌进 APK 时由 mobile_boot 用环境变量指到应用私有存储。
DB_PATH = os.environ.get("YUXIA_DB_PATH") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "chat.db")


class ChatDB:
    _lock = Lock()

    def __init__(self):
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
        # 某些受限环境（沙箱/容器）里 SQLite 无法自己创建新文件，
        # 先用 Python 建一个空文件，SQLite 即可正常初始化。
        if not os.path.exists(DB_PATH):
            with open(DB_PATH, "ab"):
                pass
        self._init_db()

    def _get_conn(self):
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_db(self):
        with self._get_conn() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS users (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    username   TEXT UNIQUE NOT NULL,
                    password   TEXT NOT NULL,
                    created_at TEXT DEFAULT (datetime('now','localtime'))
                );
                CREATE TABLE IF NOT EXISTS conversations (
                    id          TEXT PRIMARY KEY,
                    user_id     INTEGER NOT NULL DEFAULT 0,
                    title       TEXT DEFAULT '新对话',
                    created_at  TEXT DEFAULT (datetime('now','localtime')),
                    updated_at  TEXT DEFAULT (datetime('now','localtime')),
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS messages (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL,
                    role            TEXT NOT NULL CHECK(role IN ('user','assistant')),
                    content         TEXT NOT NULL,
                    channel         TEXT DEFAULT 'chat',
                    scene           TEXT DEFAULT '',
                    created_at      TEXT DEFAULT (datetime('now','localtime')),
                    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS atmosphere (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL,
                    content         TEXT NOT NULL,
                    created_at      TEXT DEFAULT (datetime('now','localtime')),
                    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS events (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL,
                    event_type      TEXT NOT NULL CHECK(event_type IN ('milestone','scene_change','emotional_shift','time_advance','random','misc')),
                    title           TEXT NOT NULL,
                    description     TEXT NOT NULL,
                    status          TEXT DEFAULT 'active' CHECK(status IN ('active','completed','pending')),
                    story_time      TEXT DEFAULT '',
                    tier            TEXT DEFAULT '',
                    created_at      TEXT DEFAULT (datetime('now','localtime')),
                    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS conversation_summaries (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL,
                    summary         TEXT NOT NULL,
                    start_msg_id    INTEGER NOT NULL,
                    end_msg_id      INTEGER NOT NULL,
                    created_at      TEXT DEFAULT (datetime('now','localtime')),
                    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
                );

                -- v3：地点实体（每个会话一份地点表）
                CREATE TABLE IF NOT EXISTS locations (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL,
                    name            TEXT NOT NULL,
                    description     TEXT DEFAULT '',
                    variants        TEXT DEFAULT '{}',
                    private         INTEGER DEFAULT 1,
                    created_at      TEXT DEFAULT (datetime('now','localtime')),
                    UNIQUE(conversation_id, name),
                    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
                );

                -- v19：生活记忆（关于青梅的事实 / 还没做完的事 / 值得留下的片段）
                -- v21：新增 self（尤夏自己的事）与 tension（还没过去的事）
                -- v23：新增 day（她过完的一天，有时效，最多显示最近几天）
                -- 和 memories 的区别：memories 是逐条对话流水，life_notes 是提炼过、
                -- 之后还会用到的「你们之间」的事；对话主模型读的是这一张表。
                CREATE TABLE IF NOT EXISTS life_notes (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL,
                    kind            TEXT NOT NULL DEFAULT 'fact'
                                    CHECK(kind IN ('fact','thread','moment','self','tension','day')),
                    text            TEXT NOT NULL,
                    status          TEXT NOT NULL DEFAULT 'open'
                                    CHECK(status IN ('open','done')),
                    importance      INTEGER DEFAULT 6,
                    story_minutes   INTEGER DEFAULT 0,
                    -- v22：心里的分量 1=有点在意 2=还在生气 3=真的伤到了（目前用于 tension）
                    intensity       INTEGER DEFAULT 1,
                    created_at      TEXT DEFAULT (datetime('now','localtime')),
                    updated_at      TEXT DEFAULT (datetime('now','localtime')),
                    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_life_notes_conv
                    ON life_notes(conversation_id, kind, status);

                -- v3：AI 小镇式记忆流（观察 / 反思 / 计划）
                CREATE TABLE IF NOT EXISTS memories (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL,
                    kind            TEXT NOT NULL DEFAULT 'observation'
                                    CHECK(kind IN ('observation','reflection','plan')),
                    text            TEXT NOT NULL,
                    importance      INTEGER DEFAULT 5,
                    story_minutes   INTEGER DEFAULT 0,
                    embedding       BLOB,
                    meta            TEXT DEFAULT '{}',
                    created_at      TEXT DEFAULT (datetime('now','localtime')),
                    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_memories_conv ON memories(conversation_id, id);
                CREATE INDEX IF NOT EXISTS idx_memories_kind ON memories(conversation_id, kind);

                -- v8：动态 NPC（煎饼摊老板这类只应付简单问答的角色）
                CREATE TABLE IF NOT EXISTS npcs (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL,
                    name            TEXT NOT NULL,
                    role            TEXT DEFAULT '',
                    location        TEXT DEFAULT '',
                    persona         TEXT DEFAULT '',
                    status          TEXT DEFAULT 'active'
                                    CHECK(status IN ('active','gone')),
                    created_at      TEXT DEFAULT (datetime('now','localtime')),
                    last_spoke_at   REAL DEFAULT 0,
                    phone           INTEGER DEFAULT 0,
                    declared        INTEGER DEFAULT 0,
                    source          TEXT DEFAULT '',
                    -- v22：这个人出现后留下的、还没处理完的事（欠人情、约好再来……）
                    note            TEXT DEFAULT '',
                    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_npcs_conv ON npcs(conversation_id, status);

                -- v11：地点里的实物（环境描写写到的道具要真的存在，并且可以被改动）
                CREATE TABLE IF NOT EXISTS props (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL,
                    location        TEXT NOT NULL,
                    name            TEXT NOT NULL,
                    state           TEXT DEFAULT '',
                    -- v22：这件东西现在的状态带来的、还没处理完的后果（洒了一地/坏了/用完要买）
                    consequence     TEXT DEFAULT '',
                    updated_at      TEXT DEFAULT (datetime('now','localtime')),
                    UNIQUE(conversation_id, location, name),
                    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_props_conv
                    ON props(conversation_id, location);

                -- v14：每天生成的日程（按故事日缓存，动态排班）
                CREATE TABLE IF NOT EXISTS day_schedules (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL,
                    day             INTEGER NOT NULL,
                    payload         TEXT DEFAULT '{}',
                    created_at      TEXT DEFAULT (datetime('now','localtime')),
                    UNIQUE(conversation_id, day),
                    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
                );

                -- v23：日计划里今天会发生的具体小事（由排当天日程时一起排出）。
                -- 到点由生活值守兑现成一条 tier=self 的事件，并落下后果；状态只走 planned → done/skipped。
                CREATE TABLE IF NOT EXISTS day_items (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL,
                    day             INTEGER NOT NULL,
                    at_minutes      INTEGER NOT NULL,
                    title           TEXT NOT NULL,
                    description     TEXT DEFAULT '',
                    location        TEXT DEFAULT '',
                    effect          TEXT DEFAULT '{}',
                    status          TEXT NOT NULL DEFAULT 'planned'
                                    CHECK(status IN ('planned','done','skipped')),
                    event_id        INTEGER DEFAULT 0,
                    created_at      TEXT DEFAULT (datetime('now','localtime')),
                    updated_at      TEXT DEFAULT (datetime('now','localtime')),
                    UNIQUE(conversation_id, at_minutes, title),
                    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_day_items_conv
                    ON day_items(conversation_id, day, status);

                -- v3：表情包索引（导入即用，缓存自动打标结果）
                CREATE TABLE IF NOT EXISTS stickers (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    path            TEXT UNIQUE NOT NULL,
                    filename        TEXT NOT NULL,
                    mtime           REAL DEFAULT 0,
                    size            INTEGER DEFAULT 0,
                    emotion         TEXT DEFAULT '',
                    tags            TEXT DEFAULT '',
                    caption         TEXT DEFAULT '',
                    tagged_by       TEXT DEFAULT '',
                    tag_attempts    INTEGER DEFAULT 0,
                    embedding       BLOB,
                    updated_at      TEXT DEFAULT (datetime('now','localtime'))
                );
            """)

    def migrate(self):
        with self._get_conn() as conn:
            # 老库补列
            for col, ddl in [
                ("story_time", "TEXT DEFAULT ''"),
                ("events_initialized", "INTEGER DEFAULT 0"),
                ("user_id", "INTEGER DEFAULT 0"),
                # v3：确定性故事时钟 + 尤夏所在地点
                ("story_minutes", "INTEGER DEFAULT 0"),
                ("current_location", "TEXT DEFAULT ''"),
                # v4：玩家位置 / 自然情境缓存 / 手机已读位置 / 最后发言时间
                ("player_location", "TEXT DEFAULT ''"),
                ("context_brief", "TEXT DEFAULT ''"),
                ("context_brief_turn", "INTEGER DEFAULT 0"),
                ("phone_read_id", "INTEGER DEFAULT 0"),
                ("last_user_at", "REAL DEFAULT 0"),
                # v5：她此刻正在做的事（自主行动 act 写入，喂给情境/对话提示词）
                ("yuxia_activity", "TEXT DEFAULT ''"),
                ("yuxia_activity_at", "INTEGER DEFAULT 0"),
                # v5：自主行动流水（防重复、算连续次数），JSON 数组
                ("autonomy_tail", "TEXT DEFAULT '[]'"),
                # v7：暂停自动推进（她不再自主行动、世界引擎停转）
                ("paused", "INTEGER DEFAULT 0"),
                # v7：她最后一次说话的时刻与通道（决定她还该等玩家多久）
                ("last_yuxia_at", "REAL DEFAULT 0"),
                ("last_yuxia_channel", "TEXT DEFAULT ''"),
                # v7：玩家平均多久回一句（秒，指数滑动平均），用来自适应等待时长
                ("reply_latency", "REAL DEFAULT 0"),
                # v8：她此刻的心情（界面头像用的颜文字由它决定）
                ("yuxia_mood", "TEXT DEFAULT ''"),
                # v8：玩家可调的行动速度 1..5（乘在等待期上，上限 20 秒）
                ("speed", "INTEGER DEFAULT 3"),
                # v9：她此刻的状态（清醒 / 睡眠 / 迷糊 / 兴奋 / 饥饿 / 饱腹 / 忙碌 / 感冒 / 发烧）
                # 睡眠时她不会有反应；不同状态说话风格不同
                ("yuxia_state", "TEXT DEFAULT ''"),
                # 这个状态是第几分钟进入的：随机事件带来的状态（忙碌/感冒/发烧）按它算过期
                ("yuxia_state_at", "INTEGER DEFAULT 0"),
                # v10：故事检查点（把掉出窗口的旧对话压缩成一份档案）+ 已压缩到第几条消息
                ("context_checkpoint", "TEXT DEFAULT ''"),
                ("checkpoint_upto", "INTEGER DEFAULT 0"),
                # v19：上一次提炼生活记忆时，玩家已经说了多少句（攒够几句再提炼一次）
                ("life_notes_upto_user", "INTEGER DEFAULT 0"),
                # v20：这段生活从哪天开始（真实日期，用来按目标日排日程 / 显示真实日期）。
                # 新会话继承上一段生活时一起带走；老会话回填为创建日。
                ("life_start_date", "TEXT DEFAULT ''"),
                # v20：当前日程时段已经对齐过/由玩家手动改过位置时记下的 key；
                # 同一个时段内不再用日程覆盖她的位置（陪青梅、翘课、被带走都算数）。
                ("schedule_sync_key", "TEXT DEFAULT ''"),
            ]:
                try:
                    conn.execute(f"ALTER TABLE conversations ADD COLUMN {col} {ddl}")
                except sqlite3.OperationalError:
                    pass

            for table, col, ddl in [
                ("events", "story_time", "TEXT DEFAULT ''"),
                ("events", "tier", "TEXT DEFAULT ''"),
                ("messages", "channel", "TEXT DEFAULT 'chat'"),
                ("messages", "scene", "TEXT DEFAULT ''"),
                # v12：动作/消息发生在故事的第几分钟（动作要有时间，不然只是嘴上说说）
                ("messages", "story_minutes", "INTEGER DEFAULT 0"),
                # v13：故事时钟锚定的真实时刻（unix 秒）：时间从此按真实世界流
                ("conversations", "story_at", "REAL DEFAULT 0"),
                # v14：玩家最后一次出现在前台的真实时刻（离线结算按它算离开了多久）
                ("conversations", "last_seen_at", "REAL DEFAULT 0"),
                # v16：最近一次偶然事件发生在故事的第几分钟（事件之间要有间隔，
                # 不能一轮接一轮地敲她的门）
                ("conversations", "last_random_event_minutes", "INTEGER DEFAULT 0"),
                # v16：手机消息的说话人（NPC 用手机回复时记名字，尤夏本人留空）
                ("messages", "speaker", "TEXT DEFAULT ''"),
                # v16：这个 NPC 是不是电话联系人（不在场也能用手机联系）
                ("npcs", "phone", "INTEGER DEFAULT 0"),
                # v16：是不是模型/剧情明确点名的人（私人空间里也认，和路边刷出来的路人区分）
                ("npcs", "declared", "INTEGER DEFAULT 0"),
                # v17：地点是不是私人空间（数据驱动，不再靠名字里有没有「房间/客厅」去猜）
                ("locations", "private", "INTEGER DEFAULT 1"),
                # v17：她声明的身体接触程度（0 无 / 1 碰到 / 2 亲密），以及发生在第几分钟
                ("conversations", "contact_level", "INTEGER DEFAULT 0"),
                ("conversations", "contact_at", "INTEGER DEFAULT 0"),
                # v18：这个人是怎么来的（declared=剧情点名 / event=偶然事件塞进来的 /
                # detect=玩家对着第三人说话时自动建的）。私人空间只认 declared。
                ("npcs", "source", "TEXT DEFAULT ''"),
                ("locations", "description", "TEXT DEFAULT ''"),
                ("locations", "variants", "TEXT DEFAULT '{}'"),
            ]:
                try:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
                except sqlite3.OperationalError:
                    pass

            # v15：钟点改为跟随真实时间。老会话的时钟停在建立时那一刻（比如永远 7:00），
            # 升级后第一次启动把它们对齐到当前的真实钟点，已经走到第几天保持不变。
            try:
                version = conn.execute("PRAGMA user_version").fetchone()[0]
            except Exception:
                version = 0
            if version < 15:
                self._realign_clock(conn)
                try:
                    conn.execute("PRAGMA user_version=15")
                except Exception:
                    pass
            # v16：手机 NPC / 说话人 / 事件间隔。只补列，不改历史数据。
            try:
                if version < 16:
                    conn.execute("PRAGMA user_version=16")
            except Exception:
                pass
            # v17：地点隐私改成数据字段。默认地点按名单标好；自定义地点保持私人
            # （宁可不站陌生人，也不要让路人凭空出现在别人家里）。
            try:
                if version < 17:
                    public = ("便利店", "大学教室", "食堂", "图书馆", "公园",
                              "咖啡店", "回家路上")
                    conn.execute("UPDATE locations SET private=1")
                    conn.executemany("UPDATE locations SET private=0 WHERE name=?",
                                     [(n,) for n in public])
                    conn.execute("PRAGMA user_version=17")
            except Exception:
                pass
            # v18：NPC 来源。老数据分不清"剧情点名的人"和"随机事件塞进来的人"，
            # 只把电话联系人认成 declared；其余 declarer 标记成 legacy——
            # 在公共场合照常出现，在私人空间里不再显示（免得旧数据里有人站在卧室）。
            try:
                if version < 18:
                    conn.execute("UPDATE npcs SET source='declared'"
                                 " WHERE source='' AND phone=1")
                    conn.execute("UPDATE npcs SET source='legacy'"
                                 " WHERE source='' AND declared=1 AND phone=0")
                    conn.execute("PRAGMA user_version=18")
            except Exception:
                pass
            # v19：生活记忆表 + 清理把「尤夏」自己当成第三人的旧 NPC。
            # 以前玩家叫「尤夏尤夏」时，判别器把昵称建成了 NPC，甚至出现
            # 一个叫「可爱尤夏」的第三人替她回话；这些不是别人，全部退场。
            try:
                if version < 19:
                    conn.execute("UPDATE npcs SET status='gone'"
                                 " WHERE name LIKE '%尤夏%' OR name LIKE '%青梅%'")
                    conn.execute("PRAGMA user_version=19")
            except Exception:
                pass
            # v20：生活起始日回填 + 日程轨道字段。老会话以创建日为生活第 1 天；
            # 新会话和继承会话在创建/继承时写入。
            try:
                if version < 20:
                    conn.execute(
                        "UPDATE conversations SET life_start_date=substr(created_at,1,10)"
                        " WHERE (life_start_date IS NULL OR life_start_date='')"
                        "   AND created_at IS NOT NULL AND created_at<>''")
                    conn.execute("PRAGMA user_version=20")
            except Exception:
                pass
            # v21：生活记忆新增 self / tension 两类。SQLite 改不了 CHECK，只能重建表；
            # 旧数据原样搬过去（包括 id、状态、时间），新库也会走一遍（表为空，无影响）。
            try:
                if version < 21:
                    conn.execute(
                        "CREATE TABLE IF NOT EXISTS life_notes_v21 ("
                        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                        " conversation_id TEXT NOT NULL,"
                        " kind TEXT NOT NULL DEFAULT 'fact'"
                        "  CHECK(kind IN ('fact','thread','moment','self','tension')),"
                        " text TEXT NOT NULL,"
                        " status TEXT NOT NULL DEFAULT 'open'"
                        "  CHECK(status IN ('open','done')),"
                        " importance INTEGER DEFAULT 6,"
                        " story_minutes INTEGER DEFAULT 0,"
                        " created_at TEXT DEFAULT (datetime('now','localtime')),"
                        " updated_at TEXT DEFAULT (datetime('now','localtime')),"
                        " FOREIGN KEY (conversation_id) REFERENCES conversations(id)"
                        "  ON DELETE CASCADE)")
                    conn.execute(
                        "INSERT OR IGNORE INTO life_notes_v21"
                        " (id, conversation_id, kind, text, status, importance,"
                        "  story_minutes, created_at, updated_at)"
                        " SELECT id, conversation_id, kind, text, status, importance,"
                        "  story_minutes, created_at, updated_at FROM life_notes")
                    conn.execute("DROP TABLE life_notes")
                    conn.execute("ALTER TABLE life_notes_v21 RENAME TO life_notes")
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_life_notes_conv"
                        " ON life_notes(conversation_id, kind, status)")
                    conn.execute("PRAGMA user_version=21")
            except Exception as e:
                print(f"[迁移] v21 life_notes 重建跳过: {e}")
            # v22：后果闭环 + 心结强度。只补列，不改旧数据。
            # props.consequence：东西现在的状态留下的待处理后果；
            # npcs.note：这个人出现后留下的待处理的事；
            # life_notes.intensity：tension 的强度（1 有点在意 / 2 还在生气 / 3 真的伤到了）。
            try:
                if version < 22:
                    for _table, _col, _ddl in (
                            ("props", "consequence", "TEXT DEFAULT ''"),
                            ("npcs", "note", "TEXT DEFAULT ''"),
                            ("life_notes", "intensity", "INTEGER DEFAULT 1")):
                        try:
                            conn.execute(f"ALTER TABLE {_table} ADD COLUMN {_col} {_ddl}")
                        except sqlite3.OperationalError:
                            pass
                    conn.execute("PRAGMA user_version=22")
            except Exception as e:
                print(f"[迁移] v22 补列跳过: {e}")
            # v23：她的日子真的发生。
            # 1) life_notes 增加 day 类型（她过完的一天；有时效，最多保留最近若干天）；
            # 2) 新增 day_items：日计划里今天会发生的具体小事，到点由生活值守兑现。
            try:
                if version < 23:
                    conn.execute(
                        "CREATE TABLE IF NOT EXISTS life_notes_v23 ("
                        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                        " conversation_id TEXT NOT NULL,"
                        " kind TEXT NOT NULL DEFAULT 'fact'"
                        "  CHECK(kind IN ('fact','thread','moment','self','tension','day')),"
                        " text TEXT NOT NULL,"
                        " status TEXT NOT NULL DEFAULT 'open'"
                        "  CHECK(status IN ('open','done')),"
                        " importance INTEGER DEFAULT 6,"
                        " story_minutes INTEGER DEFAULT 0,"
                        " intensity INTEGER DEFAULT 1,"
                        " created_at TEXT DEFAULT (datetime('now','localtime')),"
                        " updated_at TEXT DEFAULT (datetime('now','localtime')),"
                        " FOREIGN KEY (conversation_id) REFERENCES conversations(id)"
                        "  ON DELETE CASCADE)")
                    conn.execute(
                        "INSERT OR IGNORE INTO life_notes_v23"
                        " (id, conversation_id, kind, text, status, importance,"
                        "  story_minutes, intensity, created_at, updated_at)"
                        " SELECT id, conversation_id, kind, text, status, importance,"
                        "  story_minutes, COALESCE(intensity, 1), created_at, updated_at"
                        " FROM life_notes")
                    conn.execute("DROP TABLE life_notes")
                    conn.execute("ALTER TABLE life_notes_v23 RENAME TO life_notes")
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_life_notes_conv"
                        " ON life_notes(conversation_id, kind, status)")
                    conn.execute(
                        "CREATE TABLE IF NOT EXISTS day_items ("
                        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                        " conversation_id TEXT NOT NULL,"
                        " day INTEGER NOT NULL,"
                        " at_minutes INTEGER NOT NULL,"
                        " title TEXT NOT NULL,"
                        " description TEXT DEFAULT '',"
                        " location TEXT DEFAULT '',"
                        " effect TEXT DEFAULT '{}',"
                        " status TEXT NOT NULL DEFAULT 'planned'"
                        "  CHECK(status IN ('planned','done','skipped')),"
                        " event_id INTEGER DEFAULT 0,"
                        " created_at TEXT DEFAULT (datetime('now','localtime')),"
                        " updated_at TEXT DEFAULT (datetime('now','localtime')),"
                        " UNIQUE(conversation_id, at_minutes, title),"
                        " FOREIGN KEY (conversation_id) REFERENCES conversations(id)"
                        "  ON DELETE CASCADE)")
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_day_items_conv"
                        " ON day_items(conversation_id, day, status)")
                    conn.execute("PRAGMA user_version=23")
            except Exception as e:
                print(f"[迁移] v23 日子/日计划跳过: {e}")

            # v7：早期自主行动事件没有 tier 标记，按"misc + completed"回填成 self，
            # 否则她自己的动作会被当成"世界发生的事"喂回给她（AI C 产出的 misc 都是 active）
            try:
                conn.execute("UPDATE events SET tier='self'"
                             " WHERE event_type='misc' AND status='completed'"
                             " AND (tier IS NULL OR tier='')")
            except Exception:
                pass

            # 将旧对话 (user_id=0) 迁移到第一个用户
            try:
                first_user = conn.execute("SELECT MIN(id) as uid FROM users").fetchone()
                if first_user and first_user["uid"]:
                    conn.execute("UPDATE conversations SET user_id=? WHERE user_id=0", (first_user["uid"],))
            except Exception:
                pass

    @staticmethod
    def _realign_clock(conn, now=None):
        """把已有会话的钟点对齐到当前真实时间（天数保持不变），返回改动条数"""
        now = now or datetime.now()
        real = now.hour * 60 + now.minute
        try:
            rows = conn.execute("SELECT id, story_minutes FROM conversations").fetchall()
        except Exception:
            return 0
        changed = 0
        for row in rows:
            minutes = int(row["story_minutes"] or 0)
            if minutes <= 0:
                continue      # 还没走过表的会话交给 init_clock 从真实时间起步
            day = minutes // 1440
            conn.execute(
                "UPDATE conversations SET story_minutes=?, story_at=? WHERE id=?",
                (day * 1440 + real, time.time(), row["id"]))
            changed += 1
        return changed

    def sync_accounts(self, preset_accounts):
        with self._get_conn() as conn:
            for username, pw_hash in preset_accounts.items():
                existing = conn.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()
                if not existing:
                    conn.execute("INSERT INTO users(username, password) VALUES(?,?)", (username, pw_hash))
                else:
                    conn.execute("UPDATE users SET password=? WHERE username=?", (pw_hash, username))

    def get_user(self, username):
        with self._get_conn() as conn:
            return conn.execute("SELECT id, username, password FROM users WHERE username=?", (username,)).fetchone()

    # ----- 会话 (user_id 隔离) -----
    def create_conversation(self, user_id):
        conv_id = uuid.uuid4().hex[:12]
        today = datetime.now().strftime("%Y-%m-%d")
        with self._get_conn() as conn:
            conn.execute(
                "INSERT INTO conversations(id, user_id, life_start_date) VALUES(?,?,?)",
                (conv_id, user_id, today))
        return conv_id

    def get_conversations(self, user_id):
        with self._get_conn() as conn:
            rows = conn.execute("SELECT id, title, created_at, updated_at FROM conversations WHERE user_id=? ORDER BY updated_at DESC", (user_id,)).fetchall()
        return [dict(r) for r in rows]

    def get_conversation_row(self, conv_id):
        """整行会话（合并生活/后台 tick 用）"""
        with self._get_conn() as conn:
            row = conn.execute("SELECT * FROM conversations WHERE id=?", (conv_id,)).fetchone()
        return dict(row) if row else None

    def get_tick_candidates(self, active_since, limit=5):
        """后台自主 tick 的候选：未暂停、最近还活跃（last_seen_at 在窗口内）的会话"""
        with self._get_conn() as conn:
            rows = conn.execute(
                "SELECT id, user_id, last_seen_at, last_user_at FROM conversations"
                " WHERE paused=0 AND last_seen_at>=? AND last_seen_at>0"
                " ORDER BY last_seen_at DESC LIMIT ?",
                (float(active_since), int(limit))).fetchall()
        return [dict(r) for r in rows]

    def get_life_watch_candidates(self, since_ts, limit=2):
        """生活值守候选（v10.0）：未暂停、最近仍在用的生活。

        与 get_tick_candidates 的区别：窗口从 45 分钟扩到数天——玩家离开后，
        她的日计划仍要按时兑现、日子仍要收尾；旧会话与暂停的生活不动。
        """
        with self._get_conn() as conn:
            rows = conn.execute(
                "SELECT id, user_id, last_seen_at, last_user_at FROM conversations"
                " WHERE paused=0 AND last_seen_at>=? AND last_seen_at>0"
                " ORDER BY last_seen_at DESC LIMIT ?",
                (float(since_ts), int(limit))).fetchall()
        return [dict(r) for r in rows]

    def get_life_source(self, user_id, exclude_id=""):
        """新会话要接着过的那段生活：最近还在用的会话（优先有消息的）。"""
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT c.id FROM conversations c"
                " WHERE c.user_id=? AND c.id<>?"
                "   AND EXISTS (SELECT 1 FROM messages m WHERE m.conversation_id=c.id)"
                " ORDER BY c.updated_at DESC LIMIT 1",
                (user_id, exclude_id or "")).fetchone()
            if not row:
                row = conn.execute(
                    "SELECT id FROM conversations WHERE user_id=? AND id<>?"
                    " ORDER BY updated_at DESC LIMIT 1",
                    (user_id, exclude_id or "")).fetchone()
        return row["id"] if row else ""

    def inherit_life(self, src_conv, dst_conv, now_minutes=0, now_ts=None):
        """把一段生活搬到新会话：家、东西、人、记忆、时钟都继续，只有聊天窗口是新的。

        以前「新对话」等于换一个平行世界：房间、妈妈、说好的事全没了。
        现在只有消息是新的一页，生活本身接着过；要彻底重新开始得显式传 fresh。
        返回搬过去的条目数（调试/测试用）。
        """
        now_ts = float(now_ts if now_ts is not None else time.time())
        moved = 0
        with self._get_conn() as conn:
            src = conn.execute("SELECT * FROM conversations WHERE id=?", (src_conv,)).fetchone()
            if not src:
                return 0
            # 地点 / 东西 / 人 / 日程：原样带过去
            conn.execute(
                "INSERT OR IGNORE INTO locations"
                " (conversation_id, name, description, variants, private, created_at)"
                " SELECT ?, name, description, variants, private, created_at FROM locations"
                " WHERE conversation_id=?", (dst_conv, src_conv))
            moved += conn.total_changes
            conn.execute(
                "INSERT OR IGNORE INTO props"
                " (conversation_id, location, name, state, consequence, updated_at)"
                " SELECT ?, location, name, state, consequence, updated_at FROM props"
                " WHERE conversation_id=?", (dst_conv, src_conv))
            conn.execute(
                "INSERT INTO npcs(conversation_id, name, role, location, persona, status,"
                " created_at, last_spoke_at, phone, declared, source, note)"
                " SELECT ?, name, role, location, persona, status, created_at,"
                " last_spoke_at, phone, declared, source, note FROM npcs"
                " WHERE conversation_id=? AND status='active'"
                "   AND name NOT LIKE '%尤夏%' AND name NOT LIKE '%青梅%'",
                (dst_conv, src_conv))
            conn.execute(
                "INSERT OR IGNORE INTO day_schedules(conversation_id, day, payload, created_at)"
                " SELECT ?, day, payload, created_at FROM day_schedules WHERE conversation_id=?",
                (dst_conv, src_conv))
            # 还没兑现的日计划小事跟着走；已经兑现的已经变成事件一并继承
            try:
                conn.execute(
                    "INSERT OR IGNORE INTO day_items(conversation_id, day, at_minutes,"
                    " title, description, location, effect, status, event_id,"
                    " created_at, updated_at)"
                    " SELECT ?, day, at_minutes, title, description, location, effect,"
                    " 'planned', 0, created_at, updated_at FROM day_items"
                    " WHERE conversation_id=? AND status='planned'",
                    (dst_conv, src_conv))
            except Exception:
                pass
            # 生活记忆整段带走（含心结强度与日子）；旧的逐句记忆只带值得留的那部分，作为过渡期的兜底
            conn.execute(
                "INSERT INTO life_notes(conversation_id, kind, text, status, importance,"
                " story_minutes, intensity, created_at, updated_at)"
                " SELECT ?, kind, text, status, importance, story_minutes,"
                " COALESCE(intensity, 1), created_at, updated_at"
                " FROM life_notes WHERE conversation_id=? ORDER BY id ASC",
                (dst_conv, src_conv))
            conn.execute(
                "INSERT INTO memories(conversation_id, kind, text, importance, story_minutes,"
                " embedding, meta, created_at)"
                " SELECT ?, kind, text, importance, story_minutes, embedding, meta, created_at"
                " FROM (SELECT * FROM memories WHERE conversation_id=?"
                "       AND (kind='reflection' OR importance>=5) ORDER BY id DESC LIMIT 40)"
                " ORDER BY id ASC", (dst_conv, src_conv))
            # 最近发生过的真实生活（不搬旧的「故事进展」式解读事件）
            conn.execute(
                "INSERT INTO events(conversation_id, event_type, title, description, status,"
                " story_time, tier, created_at)"
                " SELECT ?, event_type, title, description, status, story_time, tier, created_at"
                " FROM (SELECT * FROM events WHERE conversation_id=?"
                "       AND (tier='self' OR event_type IN ('random','scene_change'))"
                "       ORDER BY id DESC LIMIT 40)"
                " ORDER BY id ASC", (dst_conv, src_conv))
            # 会话状态：地点、她此刻在做什么、心情、接触程度、时钟都接着来
            minutes = int(now_minutes or src["story_minutes"] or 0)
            conn.execute(
                "UPDATE conversations SET story_minutes=?, story_at=?,"
                " current_location=?, player_location=?,"
                " yuxia_activity=?, yuxia_activity_at=?,"
                " yuxia_mood=?, yuxia_state=?, yuxia_state_at=?,"
                " contact_level=?, contact_at=?,"
                " last_random_event_minutes=?, speed=?, reply_latency=?,"
                " events_initialized=1, life_notes_upto_user=0,"
                " life_start_date=?, schedule_sync_key=?,"
                " last_seen_at=?, last_user_at=0, last_yuxia_at=0, autonomy_tail='[]',"
                " context_brief='', context_brief_turn=0,"
                " context_checkpoint='', checkpoint_upto=0, phone_read_id=0, paused=0"
                " WHERE id=?",
                (minutes, now_ts,
                 src["current_location"] or "", src["player_location"] or "",
                 src["yuxia_activity"] or "", int(src["yuxia_activity_at"] or 0),
                 src["yuxia_mood"] or "", src["yuxia_state"] or "",
                 int(src["yuxia_state_at"] or 0),
                 int(src["contact_level"] or 0), int(src["contact_at"] or 0),
                 int(src["last_random_event_minutes"] or 0), int(src["speed"] or 3),
                 float(src["reply_latency"] or 0),
                 src["life_start_date"] or "", src["schedule_sync_key"] or "",
                 now_ts, dst_conv))
            moved = conn.total_changes
        return moved

    def get_conversation_created_at(self, conv_id):
        """会话建立的本地时间（故事时间按它算「第几天」）；读不出来返回 None"""
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT created_at FROM conversations WHERE id=?", (conv_id,)).fetchone()
        if not row or not row["created_at"]:
            return None
        raw = str(row["created_at"]).strip()
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
            try:
                return datetime.strptime(raw, fmt)
            except ValueError:
                continue
        return None

    def get_life_start_date(self, conv_id):
        """这段生活的真实起始日（YYYY-MM-DD）；老数据回退到创建日。"""
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT life_start_date, created_at FROM conversations WHERE id=?",
                (conv_id,)).fetchone()
        if not row:
            return ""
        raw = (row["life_start_date"] or "").strip()
        if not raw:
            raw = (row["created_at"] or "").strip()[:10]
        return raw[:10]

    def set_life_start_date(self, conv_id, date_str):
        with self._get_conn() as conn:
            conn.execute("UPDATE conversations SET life_start_date=? WHERE id=?",
                         (str(date_str or "")[:10], conv_id))

    def get_schedule_sync_key(self, conv_id):
        """当前已处理/手动改过的日程时段 key；同一时段内不用日程覆盖她。"""
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT schedule_sync_key FROM conversations WHERE id=?",
                (conv_id,)).fetchone()
        return (row["schedule_sync_key"] or "") if row else ""

    def set_schedule_sync_key(self, conv_id, key):
        with self._get_conn() as conn:
            conn.execute("UPDATE conversations SET schedule_sync_key=? WHERE id=?",
                         (str(key or "")[:120], conv_id))

    def delete_conversation(self, conv_id):
        with self._get_conn() as conn:
            conn.execute("DELETE FROM conversations WHERE id=?", (conv_id,))

    def update_conversation_title(self, conv_id, title):
        with self._get_conn() as conn:
            conn.execute("UPDATE conversations SET title=?, updated_at=datetime('now','localtime') WHERE id=?", (title, conv_id))

    def touch_conversation(self, conv_id):
        with self._get_conn() as conn:
            conn.execute("UPDATE conversations SET updated_at=datetime('now','localtime') WHERE id=?", (conv_id,))

    def is_events_initialized(self, conv_id):
        with self._get_conn() as conn:
            row = conn.execute("SELECT events_initialized FROM conversations WHERE id=?", (conv_id,)).fetchone()
        return row and row["events_initialized"] == 1

    def mark_events_initialized(self, conv_id):
        with self._get_conn() as conn:
            conn.execute("UPDATE conversations SET events_initialized=1 WHERE id=?", (conv_id,))

    def conversation_belongs_to(self, conv_id, user_id):
        with self._get_conn() as conn:
            row = conn.execute("SELECT id FROM conversations WHERE id=? AND user_id=?", (conv_id, user_id)).fetchone()
        return row is not None

    # ----- 消息 -----
    def add_message(self, conv_id, role, content):
        with self._get_conn() as conn:
            conn.execute("INSERT INTO messages(conversation_id, role, content) VALUES(?,?,?)", (conv_id, role, content))

    def get_messages(self, conv_id):
        with self._get_conn() as conn:
            rows = conn.execute("SELECT id, role, content, created_at FROM messages WHERE conversation_id=? ORDER BY id ASC", (conv_id,)).fetchall()
        return [dict(r) for r in rows]

    def get_messages_since(self, conv_id, since_id):
        with self._get_conn() as conn:
            rows = conn.execute("SELECT id, role, content, created_at FROM messages WHERE conversation_id=? AND id > ? ORDER BY id ASC", (conv_id, since_id)).fetchall()
        return [dict(r) for r in rows]

    def get_last_message_id(self, conv_id):
        with self._get_conn() as conn:
            row = conn.execute("SELECT MAX(id) as mid FROM messages WHERE conversation_id=?", (conv_id,)).fetchone()
        return row["mid"] if row and row["mid"] else 0

    def get_message_count(self, conv_id):
        with self._get_conn() as conn:
            row = conn.execute("SELECT COUNT(*) as cnt FROM messages WHERE conversation_id=? AND role='user'", (conv_id,)).fetchone()
        return row["cnt"] if row else 0

    def get_total_message_count(self, conv_id):
        """所有消息（含她的旁白、自主行动）：用来判断"情境摘要"该不该重写

        只数玩家消息会误判：玩家可能很久才说一句，中间她已经自言自语好几轮，
        摘要却还停在开头那几句上（试玩里出现过"你刚才叫了尤夏的名字"这种陈年摘要）。
        """
        with self._get_conn() as conn:
            row = conn.execute("SELECT COUNT(*) AS c FROM messages WHERE conversation_id=?",
                               (conv_id,)).fetchone()
        return int(row["c"]) if row else 0

    # ----- 环境叙述 -----
    def add_atmosphere(self, conv_id, content):
        with self._get_conn() as conn:
            conn.execute("INSERT INTO atmosphere(conversation_id, content) VALUES(?,?)", (conv_id, content))

    def get_atmosphere(self, conv_id, limit=5):
        with self._get_conn() as conn:
            rows = conn.execute("SELECT content FROM atmosphere WHERE conversation_id=? ORDER BY id DESC LIMIT ?", (conv_id, limit)).fetchall()
        return [dict(r) for r in reversed(rows)]

    # ----- 事件 -----
    def add_event(self, conv_id, event_type, title, description, status="active", story_time="", tier=""):
        with self._get_conn() as conn:
            cur = conn.execute(
                "INSERT INTO events(conversation_id, event_type, title, description, status, story_time, tier)"
                " VALUES(?,?,?,?,?,?,?)",
                (conv_id, event_type, title, description, status, story_time, tier))
            return cur.lastrowid

    def get_events(self, conv_id, limit=30):
        with self._get_conn() as conn:
            rows = conn.execute("SELECT id, event_type, title, description, status, story_time, tier, created_at"
                                " FROM events WHERE conversation_id=? ORDER BY id ASC LIMIT ?",
                                (conv_id, limit)).fetchall()
        return [dict(r) for r in rows]

    def get_life_events(self, conv_id, limit=50):
        """真实发生过的事：换地方、偶然的小事、她离线/自己做的事。

        旧版「故事总结器」自动生成的 milestone / emotional_shift 是 AI 对关系的解读，
        不是生活里发生的事实；它们还留在库里，但不再当成「近况」展示和喂回给她。
        """
        with self._get_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM events WHERE conversation_id=?"
                " AND (tier='self' OR event_type IN ('random','scene_change'))"
                " ORDER BY id DESC LIMIT ?", (conv_id, int(limit))).fetchall()
        return [dict(r) for r in reversed(rows)]

    def get_recent_events(self, conv_id, limit=20):
        """最近 N 条事件（按时间正序返回）。

        get_events 是 ORDER BY id ASC LIMIT N，取的是**最早**的 N 条；
        事件超过 N 条之后，新发生的随机事件就再也进不了上下文，
        她会一直读不到眼前刚发生的事。
        """
        with self._get_conn() as conn:
            rows = conn.execute("SELECT id, event_type, title, description, status, story_time, tier, created_at"
                                " FROM events WHERE conversation_id=? ORDER BY id DESC LIMIT ?",
                                (conv_id, limit)).fetchall()
        return [dict(r) for r in reversed(rows)]

    def update_event_status(self, event_id, status):
        with self._get_conn() as conn:
            conn.execute("UPDATE events SET status=? WHERE id=?", (status, event_id))

    def clear_events(self, conv_id):
        with self._get_conn() as conn:
            conn.execute("DELETE FROM events WHERE conversation_id=?", (conv_id,))
            conn.execute("UPDATE conversations SET events_initialized=0 WHERE id=?", (conv_id,))

    def get_latest_story_time(self, conv_id):
        with self._get_conn() as conn:
            row = conn.execute("SELECT story_time FROM events WHERE conversation_id=? AND story_time != '' ORDER BY id DESC LIMIT 1", (conv_id,)).fetchone()
        return row["story_time"] if row else ""

    # ----- 对话摘要 -----
    def add_summary(self, conv_id, summary, start_msg_id, end_msg_id):
        with self._get_conn() as conn:
            conn.execute("INSERT INTO conversation_summaries(conversation_id, summary, start_msg_id, end_msg_id) VALUES(?,?,?,?)",
                         (conv_id, summary, start_msg_id, end_msg_id))

    def get_latest_summaries(self, conv_id, limit=3):
        with self._get_conn() as conn:
            rows = conn.execute("SELECT summary, end_msg_id FROM conversation_summaries WHERE conversation_id=? ORDER BY id DESC LIMIT ?", (conv_id, limit)).fetchall()
        return [dict(r) for r in reversed(rows)]

    def get_last_summary_end_id(self, conv_id):
        with self._get_conn() as conn:
            row = conn.execute("SELECT MAX(end_msg_id) as eid FROM conversation_summaries WHERE conversation_id=?", (conv_id,)).fetchone()
        return row["eid"] if row and row["eid"] else 0

    def clear_summaries(self, conv_id):
        with self._get_conn() as conn:
            conn.execute("DELETE FROM conversation_summaries WHERE conversation_id=?", (conv_id,))

    # ----- v3：故事时钟 -----
    def get_story_minutes(self, conv_id):
        with self._get_conn() as conn:
            row = conn.execute("SELECT story_minutes FROM conversations WHERE id=?", (conv_id,)).fetchone()
        if not row:
            return None
        return row["story_minutes"] or 0

    def set_story_minutes(self, conv_id, minutes):
        """写故事时间的同时，记下对应的真实时刻（时间锚点）"""
        with self._get_conn() as conn:
            conn.execute(
                "UPDATE conversations SET story_minutes=?, story_at=? WHERE id=?",
                (int(minutes), time.time(), conv_id))

    def touch_last_seen(self, conv_id, ts=None):
        """玩家在界面上出现了一次（说话、开界面、刷新场景都算）"""
        with self._get_conn() as conn:
            conn.execute("UPDATE conversations SET last_seen_at=? WHERE id=?",
                         (float(ts if ts is not None else time.time()), conv_id))

    def get_last_seen_at(self, conv_id):
        with self._get_conn() as conn:
            row = conn.execute("SELECT last_seen_at FROM conversations WHERE id=?",
                               (conv_id,)).fetchone()
        return float(row["last_seen_at"] or 0) if row else 0.0

    def get_story_anchor(self, conv_id):
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT story_minutes, story_at FROM conversations WHERE id=?",
                (conv_id,)).fetchone()
        if not row:
            return 0, 0.0
        return int(row["story_minutes"] or 0), float(row["story_at"] or 0)

    # ----- v17：她声明的身体接触程度（事件门控读这个，不再扫词） -----
    def set_contact_level(self, conv_id, level, story_minutes=0):
        with self._get_conn() as conn:
            conn.execute(
                "UPDATE conversations SET contact_level=?, contact_at=? WHERE id=?",
                (int(level or 0), int(story_minutes or 0), conv_id))

    def get_contact_level(self, conv_id):
        """返回 (level, 发生时的故事分钟)。level 0/1/2"""
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT contact_level, contact_at FROM conversations WHERE id=?",
                (conv_id,)).fetchone()
        if not row:
            return 0, 0
        return int(row["contact_level"] or 0), int(row["contact_at"] or 0)

    # ----- v3：地点 -----
    def add_location(self, conv_id, name, description="", private=1):
        with self._get_conn() as conn:
            try:
                conn.execute(
                    "INSERT OR IGNORE INTO locations(conversation_id, name, description,"
                    " private) VALUES(?,?,?,?)",
                    (conv_id, name, description, 1 if private else 0))
            except sqlite3.Error:
                pass

    def get_location_private(self, conv_id, name):
        """这个地点是不是私人空间（没有第三个人会凭空出现）；查不到按私人算"""
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT private FROM locations WHERE conversation_id=? AND name=?",
                (conv_id, name)).fetchone()
        if not row:
            return True
        return bool(row["private"])

    def set_location_private(self, conv_id, name, private=True):
        with self._get_conn() as conn:
            conn.execute(
                "UPDATE locations SET private=? WHERE conversation_id=? AND name=?",
                (1 if private else 0, conv_id, name))

    def get_location_names(self, conv_id):
        with self._get_conn() as conn:
            rows = conn.execute("SELECT name FROM locations WHERE conversation_id=? ORDER BY id ASC", (conv_id,)).fetchall()
        return [r["name"] for r in rows]

    def get_current_location(self, conv_id):
        with self._get_conn() as conn:
            row = conn.execute("SELECT current_location FROM conversations WHERE id=?", (conv_id,)).fetchone()
        return (row["current_location"] or "") if row else ""

    def set_current_location(self, conv_id, name):
        with self._get_conn() as conn:
            conn.execute("UPDATE conversations SET current_location=? WHERE id=?", (name, conv_id))

    def clear_locations(self, conv_id):
        with self._get_conn() as conn:
            conn.execute("DELETE FROM locations WHERE conversation_id=?", (conv_id,))

    # ----- v3：记忆流 -----
    def add_memory(self, conv_id, kind, text, importance, story_minutes, embedding=None, meta="{}"):
        with self._get_conn() as conn:
            cur = conn.execute(
                "INSERT INTO memories(conversation_id, kind, text, importance, story_minutes, embedding, meta)"
                " VALUES(?,?,?,?,?,?,?)",
                (conv_id, kind, text, int(importance), int(story_minutes), embedding, meta))
            return cur.lastrowid

    def get_memories(self, conv_id, limit=600):
        with self._get_conn() as conn:
            rows = conn.execute(
                "SELECT id, kind, text, importance, story_minutes, embedding FROM memories"
                " WHERE conversation_id=? ORDER BY id DESC LIMIT ?", (conv_id, limit)).fetchall()
        return [dict(r) for r in rows]

    def get_observations_since(self, conv_id, since_id, limit=20):
        with self._get_conn() as conn:
            rows = conn.execute(
                "SELECT id, text, importance, story_minutes FROM memories"
                " WHERE conversation_id=? AND kind='observation' AND id > ? ORDER BY id ASC LIMIT ?",
                (conv_id, since_id, limit)).fetchall()
        return [dict(r) for r in rows]

    def get_latest_reflection(self, conv_id):
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT id, text, importance, story_minutes, meta FROM memories"
                " WHERE conversation_id=? AND kind='reflection' ORDER BY id DESC LIMIT 1", (conv_id,)).fetchone()
        return dict(row) if row else None

    def get_observation_importance_sum(self, conv_id, since_id=0):
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(importance),0) AS s FROM memories"
                " WHERE conversation_id=? AND kind='observation' AND id > ?", (conv_id, since_id)).fetchone()
        return int(row["s"]) if row else 0

    def count_memories(self, conv_id):
        with self._get_conn() as conn:
            row = conn.execute("SELECT COUNT(*) AS c FROM memories WHERE conversation_id=?", (conv_id,)).fetchone()
        return int(row["c"]) if row else 0

    def delete_memories(self, conv_id):
        with self._get_conn() as conn:
            conn.execute("DELETE FROM memories WHERE conversation_id=?", (conv_id,))

    # ----- v19：生活记忆（关于青梅 / 还没做完的事 / 值得留下的片段） -----
    def add_life_note(self, conv_id, kind, text, status="open", importance=6,
                      story_minutes=0, intensity=1):
        with self._get_conn() as conn:
            cur = conn.execute(
                "INSERT INTO life_notes(conversation_id, kind, text, status, importance,"
                " story_minutes, intensity) VALUES(?,?,?,?,?,?,?)",
                (conv_id, kind, text, status, int(importance), int(story_minutes),
                 max(1, min(3, int(intensity or 1)))))
            return cur.lastrowid

    def get_life_notes(self, conv_id, kind=None, status=None, limit=80):
        where = ["conversation_id=?"]
        args = [conv_id]
        if kind:
            where.append("kind=?")
            args.append(kind)
        if status:
            where.append("status=?")
            args.append(status)
        args.append(int(limit))
        with self._get_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM life_notes WHERE " + " AND ".join(where) +
                " ORDER BY id DESC LIMIT ?", args).fetchall()
        return [dict(r) for r in rows]

    def update_life_note(self, note_id, status=None, text=None, intensity=None):
        sets, args = [], []
        if status:
            sets.append("status=?")
            args.append(status)
        if text is not None:
            sets.append("text=?")
            args.append(text)
        if intensity is not None:
            sets.append("intensity=?")
            args.append(max(1, min(3, int(intensity))))
        if not sets:
            return 0
        sets.append("updated_at=datetime('now','localtime')")
        args.append(note_id)
        with self._get_conn() as conn:
            cur = conn.execute("UPDATE life_notes SET " + ", ".join(sets) +
                               " WHERE id=?", args)
            return cur.rowcount

    def count_life_notes(self, conv_id, kind=None, status=None):
        where = ["conversation_id=?"]
        args = [conv_id]
        if kind:
            where.append("kind=?")
            args.append(kind)
        if status:
            where.append("status=?")
            args.append(status)
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM life_notes WHERE " + " AND ".join(where),
                args).fetchone()
        return int(row["c"]) if row else 0

    def get_life_notes_marker(self, conv_id):
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT life_notes_upto_user FROM conversations WHERE id=?",
                (conv_id,)).fetchone()
        return int(row["life_notes_upto_user"] or 0) if row else 0

    def set_life_notes_marker(self, conv_id, user_count):
        with self._get_conn() as conn:
            conn.execute(
                "UPDATE conversations SET life_notes_upto_user=? WHERE id=?",
                (int(user_count), conv_id))

    def get_important_memories(self, conv_id, min_importance=5, limit=6):
        """旧记忆流里值得留的具体片段：生活记忆还没提炼出来时的过渡兜底。

        只取「发生过什么」的观察/事件（例如某件重要的事），不取反思——
        旧反思多是「嘴硬/边界后退」这类心理点评，喂回主对话只会让她继续演人设。
        """
        with self._get_conn() as conn:
            rows = conn.execute(
                "SELECT id, kind, text, importance, story_minutes FROM memories"
                " WHERE conversation_id=? AND kind='observation' AND importance>=?"
                " ORDER BY importance DESC, id DESC LIMIT ?",
                (conv_id, int(min_importance), int(limit))).fetchall()
        return [dict(r) for r in rows]

    # ----- v3：表情包索引 -----
    def get_sticker(self, path):
        with self._get_conn() as conn:
            row = conn.execute("SELECT * FROM stickers WHERE path=?", (path,)).fetchone()
        return dict(row) if row else None

    def upsert_sticker(self, path, filename, mtime, size):
        with self._get_conn() as conn:
            conn.execute(
                "INSERT INTO stickers(path, filename, mtime, size) VALUES(?,?,?,?)"
                " ON CONFLICT(path) DO UPDATE SET filename=excluded.filename,"
                " mtime=excluded.mtime, size=excluded.size,"
                " emotion='', tags='', caption='', tagged_by='', tag_attempts=0, embedding=NULL",
                (path, filename, mtime, size))

    def get_all_stickers(self):
        with self._get_conn() as conn:
            rows = conn.execute("SELECT * FROM stickers ORDER BY path ASC").fetchall()
        return [dict(r) for r in rows]

    def get_untagged_stickers(self, limit=200):
        with self._get_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM stickers WHERE tagged_by='' AND tag_attempts < 3 ORDER BY id ASC LIMIT ?",
                (limit,)).fetchall()
        return [dict(r) for r in rows]

    def set_sticker_tags(self, sticker_id, emotion, tags, caption, source):
        with self._get_conn() as conn:
            conn.execute(
                "UPDATE stickers SET emotion=?, tags=?, caption=?, tagged_by=?,"
                " tag_attempts=tag_attempts+1, updated_at=datetime('now','localtime') WHERE id=?",
                (emotion, tags, caption, source, sticker_id))

    def bump_sticker_attempts(self, sticker_id):
        with self._get_conn() as conn:
            conn.execute("UPDATE stickers SET tag_attempts=tag_attempts+1 WHERE id=?", (sticker_id,))

    def reset_sticker_tags(self, sticker_id):
        """清掉一条标签，让它重新排队（用于修掉早期从文件名凑出来的垃圾标签）"""
        with self._get_conn() as conn:
            conn.execute(
                "UPDATE stickers SET emotion='', tags='', caption='', tagged_by='',"
                " embedding=NULL WHERE id=?", (sticker_id,))

    def get_stickers_without_embedding(self, limit=200):
        with self._get_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM stickers WHERE embedding IS NULL AND tagged_by != '' LIMIT ?",
                (limit,)).fetchall()
        return [dict(r) for r in rows]

    def set_sticker_embedding(self, sticker_id, blob):
        with self._get_conn() as conn:
            conn.execute("UPDATE stickers SET embedding=? WHERE id=?", (blob, sticker_id))

    def delete_stickers_not_in(self, paths):
        if not paths:
            return 0
        with self._get_conn() as conn:
            marks = ",".join("?" * len(paths))
            cur = conn.execute(f"DELETE FROM stickers WHERE path NOT IN ({marks})", tuple(paths))
            return cur.rowcount or 0

    def count_stickers(self, tagged_only=False):
        sql = "SELECT COUNT(*) AS c FROM stickers"
        if tagged_only:
            sql += " WHERE tagged_by != ''"
        with self._get_conn() as conn:
            row = conn.execute(sql).fetchone()
        return int(row["c"]) if row else 0

    def get_sticker_emotions(self):
        with self._get_conn() as conn:
            rows = conn.execute(
                "SELECT DISTINCT emotion FROM stickers WHERE emotion != '' ORDER BY emotion").fetchall()
        return [r["emotion"] for r in rows]

    # ----- v4：双方位置 -----
    def get_player_location(self, conv_id):
        with self._get_conn() as conn:
            row = conn.execute("SELECT player_location FROM conversations WHERE id=?", (conv_id,)).fetchone()
        return (row["player_location"] or "") if row else ""

    def set_player_location(self, conv_id, name):
        with self._get_conn() as conn:
            conn.execute("UPDATE conversations SET player_location=? WHERE id=?", (name, conv_id))

    # ----- v4：场景描写缓存（时段 → 描写） -----
    def get_location_variants(self, conv_id, name):
        with self._get_conn() as conn:
            row = conn.execute("SELECT variants FROM locations WHERE conversation_id=? AND name=?",
                               (conv_id, name)).fetchone()
        if not row or not row["variants"]:
            return {}
        try:
            data = json.loads(row["variants"])
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def set_location_variant(self, conv_id, name, bucket, text):
        variants = self.get_location_variants(conv_id, name)
        variants[bucket] = text
        with self._get_conn() as conn:
            conn.execute("UPDATE locations SET variants=? WHERE conversation_id=? AND name=?",
                         (json.dumps(variants, ensure_ascii=False), conv_id, name))

    # ----- v4：自然情境缓存 -----
    def get_context_brief(self, conv_id):
        with self._get_conn() as conn:
            row = conn.execute("SELECT context_brief, context_brief_turn FROM conversations WHERE id=?",
                               (conv_id,)).fetchone()
        return ((row["context_brief"] or ""), (row["context_brief_turn"] or 0)) if row else ("", 0)

    def set_context_brief(self, conv_id, brief, turn):
        with self._get_conn() as conn:
            conn.execute("UPDATE conversations SET context_brief=?, context_brief_turn=? WHERE id=?",
                         (brief, int(turn), conv_id))

    # ----- v14：当天的日程 -----
    def get_day_schedule(self, conv_id, day):
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT payload FROM day_schedules WHERE conversation_id=? AND day=?",
                (conv_id, int(day))).fetchone()
        return (row["payload"] or "") if row else ""

    def set_day_schedule(self, conv_id, day, payload):
        with self._get_conn() as conn:
            conn.execute(
                "INSERT INTO day_schedules(conversation_id, day, payload) VALUES(?,?,?)"
                " ON CONFLICT(conversation_id, day) DO UPDATE SET payload=excluded.payload",
                (conv_id, int(day), payload or "{}"))

    def get_day_schedules(self, conv_id):
        with self._get_conn() as conn:
            rows = conn.execute(
                "SELECT day, payload, created_at FROM day_schedules"
                " WHERE conversation_id=? ORDER BY day ASC", (conv_id,)).fetchall()
        return [dict(r) for r in rows]

    # ----- v23：日计划小事（今天会发生的具体事） -----
    def replace_day_items(self, conv_id, day, items):
        """写入某天的日计划小事。

        尚未兑现的计划项会被覆盖重排；已经兑现（done）或跳过的保留，
        这样同一天重排日程不会把已经发生的事再演一遍。
        """
        day = int(day)
        rows = []
        for it in items or []:
            if not isinstance(it, dict):
                continue
            try:
                at = int(it.get("at", -1))
            except (TypeError, ValueError):
                continue
            if not (0 <= at < 1440):
                continue
            title = str(it.get("title") or "").strip()[:24]
            if not title:
                continue
            desc = str(it.get("description") or "").strip()[:120]
            loc = str(it.get("location") or "").strip()[:20]
            try:
                eff = json.dumps(it.get("effect") or {}, ensure_ascii=False)
            except Exception:
                eff = "{}"
            rows.append((conv_id, day, day * 1440 + at, title, desc, loc, eff))
        with self._get_conn() as conn:
            conn.execute(
                "DELETE FROM day_items WHERE conversation_id=? AND day=? AND status='planned'",
                (conv_id, day))
            for r in rows:
                conn.execute(
                    "INSERT OR IGNORE INTO day_items"
                    " (conversation_id, day, at_minutes, title, description, location, effect)"
                    " VALUES(?,?,?,?,?,?,?)", r)
        return len(rows)

    def get_day_items(self, conv_id, day=None, status=None, limit=200):
        where = ["conversation_id=?"]
        args = [conv_id]
        if day is not None:
            where.append("day=?")
            args.append(int(day))
        if status:
            where.append("status=?")
            args.append(status)
        args.append(int(limit))
        with self._get_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM day_items WHERE " + " AND ".join(where) +
                " ORDER BY at_minutes ASC, id ASC LIMIT ?", args).fetchall()
        return [dict(r) for r in rows]

    def count_day_items(self, conv_id, day=None):
        where, args = ["conversation_id=?"], [conv_id]
        if day is not None:
            where.append("day=?")
            args.append(int(day))
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM day_items WHERE " + " AND ".join(where),
                args).fetchone()
        return int(row["c"]) if row else 0

    def get_pending_day_items(self, conv_id, until_minutes, limit=50):
        """到点还没兑现的日计划小事（at_minutes <= until）"""
        with self._get_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM day_items WHERE conversation_id=? AND status='planned'"
                " AND at_minutes<=? ORDER BY at_minutes ASC, id ASC LIMIT ?",
                (conv_id, int(until_minutes), int(limit))).fetchall()
        return [dict(r) for r in rows]

    def mark_day_item(self, item_id, status="done", event_id=0):
        with self._get_conn() as conn:
            cur = conn.execute(
                "UPDATE day_items SET status=?, event_id=?,"
                " updated_at=datetime('now','localtime') WHERE id=?",
                (status, int(event_id or 0), int(item_id)))
            return cur.rowcount

    # ----- v23：日子记忆（life_notes.kind='day'，每天一条，有时效） -----
    def upsert_day_note(self, conv_id, day, text, keep=14):
        """写入/更新某一天的日子小结；只保留最近 keep 天。"""
        day = int(day)
        text = (text or "").strip()
        if not text:
            return 0
        base = day * 1440
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT id FROM life_notes WHERE conversation_id=? AND kind='day'"
                " AND story_minutes=? ORDER BY id DESC LIMIT 1",
                (conv_id, base)).fetchone()
            if row:
                conn.execute(
                    "UPDATE life_notes SET text=?, updated_at=datetime('now','localtime')"
                    " WHERE id=?", (text, row["id"]))
                note_id = row["id"]
            else:
                cur = conn.execute(
                    "INSERT INTO life_notes(conversation_id, kind, text, status,"
                    " importance, story_minutes, intensity) VALUES(?,?,?,?,?,?,?)",
                    (conv_id, "day", text, "open", 7, base, 1))
                note_id = cur.lastrowid
            try:
                keep_n = max(1, int(keep))
                rows = conn.execute(
                    "SELECT id FROM life_notes WHERE conversation_id=? AND kind='day'"
                    " ORDER BY story_minutes DESC, id DESC", (conv_id,)).fetchall()
                keep_ids = [r["id"] for r in rows[:keep_n]]
                if keep_ids:
                    marks = ",".join("?" for _ in keep_ids)
                    conn.execute(
                        "DELETE FROM life_notes WHERE conversation_id=? AND kind='day'"
                        " AND id NOT IN (" + marks + ")",
                        [conv_id] + keep_ids)
            except Exception:
                pass
        return note_id

    def get_day_notes(self, conv_id, limit=30):
        with self._get_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM life_notes WHERE conversation_id=? AND kind='day'"
                " ORDER BY story_minutes DESC, id DESC LIMIT ?",
                (conv_id, int(limit))).fetchall()
        return [dict(r) for r in rows]

    def count_day_notes(self, conv_id):
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM life_notes WHERE conversation_id=?"
                " AND kind='day'", (conv_id,)).fetchone()
        return int(row["c"]) if row else 0

    # ----- v11：地点里的实物 -----
    def get_props(self, conv_id, location, limit=12):
        with self._get_conn() as conn:
            rows = conn.execute(
                "SELECT name, state, consequence FROM props"
                " WHERE conversation_id=? AND location=?"
                " ORDER BY id ASC LIMIT ?",
                (conv_id, location, int(limit))).fetchall()
        return [dict(r) for r in rows]

    def get_all_props(self, conv_id, limit=40):
        """整个会话里所有地点的东西（世界记录员/合并生活要用）"""
        with self._get_conn() as conn:
            rows = conn.execute(
                "SELECT location, name, state, consequence, updated_at FROM props"
                " WHERE conversation_id=? ORDER BY updated_at DESC, id DESC LIMIT ?",
                (conv_id, int(limit))).fetchall()
        return [dict(r) for r in rows]

    def set_prop(self, conv_id, location, name, state, consequence=None):
        """记一样东西的状态（同名就更新）

        `consequence=None`：保留原来的后果（只动位置/状态时别把待处理的事抹掉）；
        传空串表示后果已处理完；传文字表示留下新的后果。
        """
        name = (name or "").strip()[:16]
        if not name or not location:
            return None
        st = (state or "").strip()[:40]
        with self._get_conn() as conn:
            if consequence is None:
                conn.execute(
                    "INSERT INTO props(conversation_id, location, name, state) VALUES(?,?,?,?)"
                    " ON CONFLICT(conversation_id, location, name)"
                    " DO UPDATE SET state=excluded.state, updated_at=datetime('now','localtime')",
                    (conv_id, location, name, st))
            else:
                cq = (consequence or "").strip()[:60]
                conn.execute(
                    "INSERT INTO props(conversation_id, location, name, state, consequence)"
                    " VALUES(?,?,?,?,?)"
                    " ON CONFLICT(conversation_id, location, name)"
                    " DO UPDATE SET state=excluded.state, consequence=excluded.consequence,"
                    " updated_at=datetime('now','localtime')",
                    (conv_id, location, name, st, cq))
        return name

    def delete_prop(self, conv_id, location, name):
        """东西被带走/扔掉/彻底没了：从清单里移除"""
        with self._get_conn() as conn:
            cur = conn.execute(
                "DELETE FROM props WHERE conversation_id=? AND location=? AND name=?",
                (conv_id, location, (name or "").strip()[:16]))
            return cur.rowcount

    def get_prop_names(self, conv_id, location):
        return [p["name"] for p in self.get_props(conv_id, location)]

    # ----- v10：故事检查点（旧对话压缩） -----
    def get_checkpoint(self, conv_id):
        """返回 (检查点正文, 已覆盖到的消息 id)"""
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT context_checkpoint, checkpoint_upto FROM conversations WHERE id=?",
                (conv_id,)).fetchone()
        return ((row["context_checkpoint"] or ""), int(row["checkpoint_upto"] or 0)) if row else ("", 0)

    def set_checkpoint(self, conv_id, text, upto_id):
        with self._get_conn() as conn:
            conn.execute("UPDATE conversations SET context_checkpoint=?, checkpoint_upto=? WHERE id=?",
                         (text or "", int(upto_id or 0), conv_id))

    # ----- v4：消息通道（chat / phone） -----
    def add_message(self, conv_id, role, content, channel="chat", scene="", story_minutes=0,
                    speaker=""):
        with self._get_conn() as conn:
            cur = conn.execute(
                "INSERT INTO messages(conversation_id, role, content, channel, scene,"
                " story_minutes, speaker) VALUES(?,?,?,?,?,?,?)",
                (conv_id, role, content, channel, scene, int(story_minutes or 0),
                 (speaker or "").strip()[:16]))
            return cur.lastrowid

    def get_messages(self, conv_id, channel=None):
        with self._get_conn() as conn:
            if channel:
                rows = conn.execute(
                    "SELECT id, role, content, channel, scene, story_minutes, speaker, created_at"
                    " FROM messages"
                    " WHERE conversation_id=? AND channel=? ORDER BY id ASC",
                    (conv_id, channel)).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, role, content, channel, scene, story_minutes, speaker, created_at"
                    " FROM messages WHERE conversation_id=? ORDER BY id ASC",
                    (conv_id,)).fetchall()
        return [dict(r) for r in rows]

    def get_phone_messages(self, conv_id, since_id=0, limit=200):
        with self._get_conn() as conn:
            rows = conn.execute(
                "SELECT id, role, content, speaker, created_at FROM messages"
                " WHERE conversation_id=? AND channel='phone' AND id > ?"
                " ORDER BY id ASC LIMIT ?", (conv_id, since_id, limit)).fetchall()
        return [dict(r) for r in rows]

    def get_phone_unread(self, conv_id):
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM messages"
                " WHERE conversation_id=? AND channel='phone' AND role='assistant'"
                " AND id > COALESCE((SELECT phone_read_id FROM conversations WHERE id=?),0)",
                (conv_id, conv_id)).fetchone()
        return int(row["c"]) if row else 0

    def mark_phone_read(self, conv_id):
        with self._get_conn() as conn:
            conn.execute(
                "UPDATE conversations SET phone_read_id = COALESCE("
                "(SELECT MAX(id) FROM messages WHERE conversation_id=?),0) WHERE id=?",
                (conv_id, conv_id))

    # ----- v4：玩家最后发言时间（用于"闲置"自主行动） -----
    def set_last_user_at(self, conv_id, ts):
        with self._get_conn() as conn:
            conn.execute("UPDATE conversations SET last_user_at=? WHERE id=?", (float(ts), conv_id))

    def get_last_user_at(self, conv_id):
        with self._get_conn() as conn:
            row = conn.execute("SELECT last_user_at FROM conversations WHERE id=?", (conv_id,)).fetchone()
        return float(row["last_user_at"] or 0) if row else 0.0

    # ----- v5：尤夏此刻的活动 + 自主行动流水 -----
    def set_yuxia_activity(self, conv_id, text, story_minutes=0):
        with self._get_conn() as conn:
            conn.execute("UPDATE conversations SET yuxia_activity=?, yuxia_activity_at=? WHERE id=?",
                         (text or "", int(story_minutes or 0), conv_id))

    def get_yuxia_activity(self, conv_id):
        """她此刻在做的事；太久以前的（超过一个时段）就当已经做完了"""
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT yuxia_activity, yuxia_activity_at FROM conversations WHERE id=?",
                (conv_id,)).fetchone()
        if not row:
            return ("", 0)
        return ((row["yuxia_activity"] or ""), int(row["yuxia_activity_at"] or 0))

    def clear_yuxia_activity(self, conv_id):
        with self._get_conn() as conn:
            conn.execute("UPDATE conversations SET yuxia_activity='', yuxia_activity_at=0 WHERE id=?",
                         (conv_id,))

    def get_autonomy_tail(self, conv_id, limit=8):
        with self._get_conn() as conn:
            row = conn.execute("SELECT autonomy_tail FROM conversations WHERE id=?", (conv_id,)).fetchone()
        if not row or not row["autonomy_tail"]:
            return []
        try:
            data = json.loads(row["autonomy_tail"])
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def push_autonomy(self, conv_id, entry, keep=16):
        """记录一次自主行动（action/text/at），用于防重复与连续次数统计"""
        tail = self.get_autonomy_tail(conv_id, keep)
        tail.append(entry)
        tail = tail[-keep:]
        with self._get_conn() as conn:
            conn.execute("UPDATE conversations SET autonomy_tail=? WHERE id=?",
                         (json.dumps(tail, ensure_ascii=False), conv_id))
        return tail

    # ----- v7：暂停自动推进 -----
    def set_paused(self, conv_id, paused):
        with self._get_conn() as conn:
            conn.execute("UPDATE conversations SET paused=? WHERE id=?",
                         (1 if paused else 0, conv_id))

    def is_paused(self, conv_id):
        with self._get_conn() as conn:
            row = conn.execute("SELECT paused FROM conversations WHERE id=?", (conv_id,)).fetchone()
        return bool(row and row["paused"])

    # ----- v8：她的心情（头像用）与行动速度 -----
    def set_yuxia_mood(self, conv_id, mood):
        with self._get_conn() as conn:
            conn.execute("UPDATE conversations SET yuxia_mood=? WHERE id=?",
                         (str(mood or "")[:8], conv_id))

    def get_yuxia_mood(self, conv_id):
        with self._get_conn() as conn:
            row = conn.execute("SELECT yuxia_mood FROM conversations WHERE id=?",
                               (conv_id,)).fetchone()
        return (row["yuxia_mood"] or "") if row else ""

    def set_speed(self, conv_id, speed):
        with self._get_conn() as conn:
            conn.execute("UPDATE conversations SET speed=? WHERE id=?",
                         (int(speed), conv_id))

    def get_speed(self, conv_id, default=3):
        with self._get_conn() as conn:
            row = conn.execute("SELECT speed FROM conversations WHERE id=?", (conv_id,)).fetchone()
        value = row["speed"] if row else None
        return int(value or default)

    # ----- v7：她最后一次说话（用于"先等玩家，等不及了才行动"） -----
    # ----- v9：她的状态（清醒 / 睡眠 / 迷糊 / 兴奋 / 饥饿 / 饱腹）-----
    def set_yuxia_state(self, conv_id, state):
        with self._get_conn() as conn:
            conn.execute("UPDATE conversations SET yuxia_state=? WHERE id=?", (state, conv_id))

    def get_yuxia_state(self, conv_id, default=""):
        with self._get_conn() as conn:
            row = conn.execute("SELECT yuxia_state FROM conversations WHERE id=?",
                               (conv_id,)).fetchone()
        return ((row["yuxia_state"] or default) if row else default)

    def set_yuxia_state_at(self, conv_id, minutes):
        with self._get_conn() as conn:
            conn.execute("UPDATE conversations SET yuxia_state_at=? WHERE id=?",
                         (int(minutes), conv_id))

    def get_yuxia_state_at(self, conv_id):
        with self._get_conn() as conn:
            row = conn.execute("SELECT yuxia_state_at FROM conversations WHERE id=?",
                               (conv_id,)).fetchone()
        return int(row["yuxia_state_at"] or 0) if row else 0

    def set_last_yuxia_at(self, conv_id, ts, channel="chat"):
        with self._get_conn() as conn:
            conn.execute("UPDATE conversations SET last_yuxia_at=?, last_yuxia_channel=? WHERE id=?",
                         (float(ts), channel or "chat", conv_id))

    def get_last_yuxia(self, conv_id):
        """返回 (最后一次说话的墙钟时间, 通道)"""
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT last_yuxia_at, last_yuxia_channel FROM conversations WHERE id=?",
                (conv_id,)).fetchone()
        if not row:
            return (0.0, "")
        return (float(row["last_yuxia_at"] or 0), row["last_yuxia_channel"] or "")

    # ----- v7：玩家的回复速度（自适应等待时长用）-----
    def update_reply_latency(self, conv_id, seconds, alpha=0.4):
        """把一次"她说完 → 玩家开回"的间隔并进滑动平均"""
        seconds = max(1.0, min(float(seconds), 3600.0))
        with self._get_conn() as conn:
            row = conn.execute("SELECT reply_latency FROM conversations WHERE id=?",
                               (conv_id,)).fetchone()
            old = float(row["reply_latency"] or 0) if row else 0.0
            value = seconds if old <= 0 else (old * (1 - alpha) + seconds * alpha)
            conn.execute("UPDATE conversations SET reply_latency=? WHERE id=?",
                         (round(value, 2), conv_id))
        return value

    def get_reply_latency(self, conv_id):
        with self._get_conn() as conn:
            row = conn.execute("SELECT reply_latency FROM conversations WHERE id=?",
                               (conv_id,)).fetchone()
        return float(row["reply_latency"] or 0) if row else 0.0

    # ----- v8：动态 NPC -----
    def add_npc(self, conv_id, name, role="", location="", persona="", phone=0,
                declared=0, source=""):
        with self._get_conn() as conn:
            cur = conn.execute(
                "INSERT INTO npcs(conversation_id, name, role, location, persona, phone,"
                " declared, source) VALUES(?,?,?,?,?,?,?,?)",
                (conv_id, name, role, location, persona, int(phone), int(declared),
                 (source or "").strip()[:16]))
            return cur.lastrowid

    def get_npcs(self, conv_id, status="active", location=None):
        with self._get_conn() as conn:
            if location:
                rows = conn.execute(
                    "SELECT * FROM npcs WHERE conversation_id=? AND status=? AND location=?"
                    " ORDER BY id ASC", (conv_id, status, location)).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM npcs WHERE conversation_id=? AND status=?"
                    " ORDER BY id ASC", (conv_id, status)).fetchall()
        return [dict(r) for r in rows]

    def get_npc(self, npc_id):
        with self._get_conn() as conn:
            row = conn.execute("SELECT * FROM npcs WHERE id=?", (npc_id,)).fetchone()
        return dict(row) if row else None

    def find_npc(self, conv_id, name, location=None):
        with self._get_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM npcs WHERE conversation_id=? AND status='active' AND name=?",
                (conv_id, name)).fetchall()
        for r in rows:
            if location is None or r["location"] == location:
                return dict(r)
        return None

    def find_npc_any(self, conv_id, name):
        """不管在不在场：用来让离开的人再次出现时复活，而不是新建一个同名的人"""
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT * FROM npcs WHERE conversation_id=? AND name=?"
                " ORDER BY CASE WHEN status='active' THEN 0 ELSE 1 END, id DESC LIMIT 1",
                (conv_id, name)).fetchone()
        return dict(row) if row else None

    def set_npc_status(self, npc_id, status):
        with self._get_conn() as conn:
            conn.execute("UPDATE npcs SET status=? WHERE id=?", (status, npc_id))

    def update_npc_note(self, conv_id, name, note):
        """记下这个人出现后留下的、还没处理完的事；空串表示处理完了"""
        with self._get_conn() as conn:
            cur = conn.execute(
                "UPDATE npcs SET note=? WHERE conversation_id=? AND name=? AND status='active'",
                ((note or "").strip()[:60], conv_id, name))
            return cur.rowcount

    def set_npc_location(self, npc_id, location):
        with self._get_conn() as conn:
            conn.execute("UPDATE npcs SET location=? WHERE id=?", (location, npc_id))

    def set_npc_phone(self, npc_id, phone=True):
        with self._get_conn() as conn:
            conn.execute("UPDATE npcs SET phone=? WHERE id=?", (1 if phone else 0, npc_id))

    def set_npc_declared(self, npc_id):
        with self._get_conn() as conn:
            conn.execute("UPDATE npcs SET declared=1 WHERE id=?", (npc_id,))

    def set_npc_source(self, npc_id, source):
        with self._get_conn() as conn:
            conn.execute("UPDATE npcs SET source=? WHERE id=?",
                         ((source or "").strip()[:16], npc_id))

    def get_phone_contacts(self, conv_id):
        """能用手机联系到的人（电话联系人）：不在场也能发消息"""
        with self._get_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM npcs WHERE conversation_id=? AND status='active' AND phone=1"
                " ORDER BY id ASC", (conv_id,)).fetchall()
        return [dict(r) for r in rows]

    # ----- v16：偶然事件的间隔 -----
    def get_last_random_event_minutes(self, conv_id):
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT last_random_event_minutes FROM conversations WHERE id=?",
                (conv_id,)).fetchone()
        return int(row["last_random_event_minutes"] or 0) if row else 0

    def set_last_random_event_minutes(self, conv_id, minutes):
        with self._get_conn() as conn:
            conn.execute(
                "UPDATE conversations SET last_random_event_minutes=? WHERE id=?",
                (int(minutes or 0), conv_id))

    def touch_npc(self, npc_id, ts):
        with self._get_conn() as conn:
            conn.execute("UPDATE npcs SET last_spoke_at=? WHERE id=?", (float(ts), npc_id))

    def count_npcs(self, conv_id, status="active"):
        with self._get_conn() as conn:
            row = conn.execute("SELECT COUNT(*) AS c FROM npcs WHERE conversation_id=? AND status=?",
                               (conv_id, status)).fetchone()
        return int(row["c"]) if row else 0
