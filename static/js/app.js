/**
 * AI 情感助手 - 前端类架构 (优化版)
 * - AI A JSON 格式解析 + 分离渲染（对白/动作/消息/表情包）
 * - 异步氛围/事件 API 调用
 * - 表情包随机选取
 */
class AuthManager {
    constructor() {
        this.overlay = document.getElementById('loginOverlay');
        this.usernameInput = document.getElementById('loginUsername');
        this.passwordInput = document.getElementById('loginPassword');
        this.rememberCheck = document.getElementById('rememberPwd');
        this.btnLogin = document.getElementById('btnLogin');
        this.errorEl = document.getElementById('loginError');
        this.offlineEl = document.getElementById('loginOffline');
        this.retryBtn = document.getElementById('btnRetryConnect');
        this._retryTimer = null;
        this._bindEvents();
    }
    _bindEvents() {
        this.btnLogin.addEventListener('click', () => this._handleLogin());
        this.passwordInput.addEventListener('keydown', (e) => { if (e.key === 'Enter') this._handleLogin(); });
        this.usernameInput.addEventListener('keydown', (e) => { if (e.key === 'Enter') this.passwordInput.focus(); });
        if (this.retryBtn) this.retryBtn.addEventListener('click', () => this._reconnect());
    }
    async init() {
        if (!await this._ping()) { this._showOverlay(); this._showOffline(); return false; }
        this._hideOffline();
        const valid = await this._verifyToken();
        if (valid) { this._hideOverlay(); return true; }
        this._showOverlay(); return false;
    }
    async _reconnect() {
        const ok = await this.init();
        if (ok) onAuthSuccess();
    }
    // 后端存活探测：区别于"未登录"，只是证明 127.0.0.1:PORT 上的进程还在
    async _ping() {
        try {
            const ctrl = new AbortController();
            const timer = setTimeout(() => ctrl.abort(), 3000);
            const res = await fetch('/api/ping', { cache: 'no-store', signal: ctrl.signal });
            clearTimeout(timer);
            return res.ok;
        } catch { return false; }
    }
    async _verifyToken() {
        try { const res = await fetch('/api/auth/verify', { credentials: 'include' }); return (await res.json()).valid === true; }
        catch { return false; }
    }
    async _handleLogin() {
        const username = this.usernameInput.value.trim();
        const password = this.passwordInput.value;
        const remember = this.rememberCheck.checked;
        if (!username || !password) { this._showError('请输入用户名和密码'); return; }
        this.btnLogin.disabled = true; this.errorEl.textContent = '';
        try {
            const res = await fetch('/api/auth/login', { method: 'POST', credentials: 'include', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ username, password, remember }) });
            const data = await res.json();
            if (data.success) { this._hideOffline(); this._hideOverlay(); onAuthSuccess(); }
            else { this._showError(data.error || '登录失败'); this.passwordInput.value = ''; this.passwordInput.focus(); }
        } catch { this._showOffline(); }
        this.btnLogin.disabled = false;
    }
    // 后端掉线：明确告知原因，并每 5 秒自动重连（重启 python app.py 后页面自己恢复）
    _showOffline() {
        if (this.offlineEl) this.offlineEl.classList.remove('hidden');
        if (this._retryTimer) return;
        this._retryTimer = setInterval(() => this._reconnect(), 5000);
    }
    _hideOffline() {
        if (this.offlineEl) this.offlineEl.classList.add('hidden');
        if (this._retryTimer) { clearInterval(this._retryTimer); this._retryTimer = null; }
    }
    _showError(msg) { this.errorEl.textContent = msg; this.errorEl.style.animation = 'none'; this.errorEl.offsetHeight; this.errorEl.style.animation = 'fadeIn 0.3s ease-out'; setTimeout(() => { this.errorEl.textContent = ''; }, 3000); }
    _showOverlay() { this.overlay.classList.remove('hidden'); this.usernameInput.focus(); }
    _hideOverlay() { this.overlay.classList.add('hidden'); }
}
const authFetch = (url, options = {}) => {
    const extra = (window.apiKeyManager && window.apiKeyManager.getHeaders()) || {};
    return fetch(url, {
        ...options,
        credentials: 'include',
        headers: { ...(options.headers || {}), ...extra },
    });
};

// 把"本该是结构化的整段 JSON"还原成里面的文本。
// 用于兜底：模型偶尔把 {"消息": "..."} 原样存进消息（例如用了中文引号/冒号导致解析失败），
// 历史里就会显示成一坨 JSON。这里在渲染时再拆一次。
// 模型偶尔会把说话人前缀也写进台词（"尤夏：……别揉。"），显示前一刀切掉。
// 只剥开头一层，正文里正常出现的"尤夏"不动。
// 心情 → 头像颜文字（和服务端 config.MOOD_FACES 保持一致）
const MOOD_FACES = {
    '平静': '(ᗜ ‸ ᗜ)', '开心': '(ᗜ ᴗ ᗜ)', '认真': '(ᗜ ・ ᗜ)', '害羞': '(ᗜ ﹏ ᗜ)',
    '放松': '(ᗜ ω ᗜ)', '无语': '(ᗜ _ ᗜ)', '惊讶': '(ᗜ o ᗜ)', '不爽': '(● ‸ ●)',
};
function moodFace(mood) {
    return MOOD_FACES[mood] || '';
}
const SPEAKER_PREFIX_RE = /^\s*(?:尤夏|青梅|她|我|对方|旁白)\s*[:：]\s*/;
function stripSpeakerPrefix(text) {
    return String(text == null ? '' : text).replace(SPEAKER_PREFIX_RE, '');
}
// 颜文字里的空格换成不断行空格：气泡一窄，(ᗜ ‸ ᗜ) 就会被折成 "(ᗜ ﹏" + "ᗜ)" 两行
const KAOMOJI_RE = /[（(][^（()）]{0,16}[）)]/g;
const KAOMOJI_MARK_RE = /[ᗜ●￣ω‸・﹏_]/;
function protectKaomoji(text) {
    return String(text == null ? '' : text).replace(KAOMOJI_RE, (m) =>
        KAOMOJI_MARK_RE.test(m) ? m.replace(/ /g, '\u00a0') : m);
}
function unwrapStructured(text) {
    const t = (text || '').trim();
    if (!t.startsWith('{')) return text;
    const norm = t.replace(/[“”]/g, '"').replace(/(?<=")\s*[：:]\s*/g, ': ');
    try {
        const o = JSON.parse(norm);
        if (o && typeof o === 'object') {
            if (o['消息']) return String(o['消息']);
            if (o['对白']) return String(o['对白']);
            if (o['text']) return String(o['text']);
        }
    } catch (e) { /* 不是 JSON，原样返回 */ }
    return text;
}

// 一条回复拆成几个气泡：和服务端 _bubble_parts 同一套规则（按句读切，长句按逗号硬拆）。
// 服务端已经一条一句存好了；流式显示还没经过服务端，所以这里再拆一次，
// 否则一整段话会挤成一个长条，看起来不像在发消息。
const BUBBLE_SENT_RE = /(?<=[。！？!?])/;
function splitBubbles(text, limit = 24, maxParts = 5) {
    const raw = String(text == null ? '' : text).trim();
    if (!raw) return [];
    const out = [];
    const pushLong = (piece) => {
        let rest = piece;
        while (rest.length > limit) {
            out.push(rest.slice(0, limit));
            rest = rest.slice(limit);
        }
        if (rest) out.push(rest);
    };
    raw.split(BUBBLE_SENT_RE).forEach((part) => {
        const seg = part.trim();
        if (!seg) return;
        if (seg.length <= limit) {
            out.push(seg);
            return;
        }
        // 太长：按逗号凑到 limit 以内
        let buf = '';
        seg.split(/(?<=[，,、；;])/).forEach((s) => {
            if (!s) return;
            if (buf.length + s.length <= limit) {
                buf += s;
                return;
            }
            if (buf) out.push(buf);
            buf = '';
            if (s.length <= limit) buf = s;
            else pushLong(s);
        });
        if (buf) out.push(buf);
    });
    return (out.length ? out : [raw]).slice(0, maxParts);
}

// 故事时间格式化：服务端输出「第N天 HH:MM」，界面上的钟自己往前走
const CN_DIGITS = '零一二三四五六七八九';
function cnNumber(n) {
    n = Math.max(0, Math.floor(n));
    if (n < 10) return CN_DIGITS[n];
    if (n < 20) return '十' + (n % 10 ? CN_DIGITS[n % 10] : '');
    if (n < 100) return CN_DIGITS[Math.floor(n / 10)] + '十' + (n % 10 ? CN_DIGITS[n % 10] : '');
    return String(n);
}
function formatStoryMinutes(minutes) {
    const m = Math.max(0, Math.floor(minutes));
    const h = Math.floor((m % 1440) / 60);
    const mm = m % 60;
    return `第${cnNumber(Math.floor(m / 1440) + 1)}天 ${String(h).padStart(2, '0')}:${String(mm).padStart(2, '0')}`;
}
// 界面用的真实时间：生活起始日 + 故事分钟 →「12月15日 周二 16:53」
function formatWallClock(minutes, startDate) {
    const m = Math.max(0, Math.floor(minutes));
    const raw = String(startDate || '').slice(0, 10);
    const parts = raw.split('-').map(Number);
    if (parts.length < 3 || parts.some(Number.isNaN)) return formatStoryMinutes(m);
    const d = new Date(parts[0], parts[1] - 1, parts[2]);
    d.setDate(d.getDate() + Math.floor(m / 1440));
    const week = '日一二三四五六'[d.getDay()];
    const h = Math.floor((m % 1440) / 60);
    const mm = m % 60;
    return `${d.getMonth() + 1}月${d.getDate()}日 周${week} ${String(h).padStart(2, '0')}:${String(mm).padStart(2, '0')}`;
}

// 表情包图片消息：{"表情包": 路径, "url": 地址, "desc": 说明}
// 注意她自己的 JSON 里也有「表情包」字段（存的是情绪词），所以必须靠 url 区分。
function stickerMessageOf(text) {
    const t = (text || '').trim();
    if (!t.startsWith('{') || t.indexOf('"表情包"') < 0) return null;
    try {
        const o = JSON.parse(t);
        if (o && o['表情包'] && o.url) return o;
    } catch (e) { /* 不是图片消息 */ }
    return null;
}

const SVG_ICONS = {
    scene_change: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="#6b7280" stroke-width="1.5"><path d="M3 8h10M8 3l5 5-5 5"/></svg>',
    random: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="#f59e0b" stroke-width="1.5"><rect x="2.5" y="2.5" width="11" height="11" rx="3"/><circle cx="5.5" cy="5.5" r="1.2"/><circle cx="10.5" cy="5.5" r="1.2"/><circle cx="8" cy="9" r="1"/></svg>',
    misc: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="#a0aec0" stroke-width="1.5"><circle cx="8" cy="8" r="2"/><path d="M8 1v2m0 10v2M1 8h2m10 0h2"/></svg>',
};

// ── 表情包：导入即用，由后端按情绪语义匹配（无需人工分类） ──
let STICKER_STATS = { total: 0, tagged: 0, emotions: [] };

async function loadStickerStats() {
    try {
        const res = await fetch('/api/stickers/stats');
        STICKER_STATS = await res.json();
    } catch (e) {
        STICKER_STATS = { total: 0, tagged: 0, emotions: [] };
    }
}

class AnimationEngine {
    static slideIn(el, delay = 0) { el.style.animation = 'none'; el.offsetHeight; el.style.animation = `messageSlideIn 0.35s cubic-bezier(0.34, 1.56, 0.64, 1) ${delay}ms both`; }
    static fadeIn(el) { el.style.animation = 'none'; el.offsetHeight; el.style.animation = 'fadeIn 0.4s ease-out both'; }
    static scrollToBottom(container) { container.scrollTo({ top: container.scrollHeight, behavior: 'smooth' }); }
    static showThinking(container) { const row = document.createElement('div'); row.className = 'message-row assistant'; row.id = 'thinkingRow'; const bubble = document.createElement('div'); bubble.className = 'message-bubble thinking-indicator'; for (let i = 0; i < 3; i++) { const dot = document.createElement('span'); dot.className = 'thinking-dot'; bubble.appendChild(dot); } row.appendChild(bubble); container.appendChild(row); row.style.animation = 'messageSlideIn 0.3s cubic-bezier(0.34, 1.56, 0.64, 1) both'; this.scrollToBottom(container); return row; }
    static hideThinking() { const row = document.getElementById('thinkingRow'); if (row) { row.style.opacity = '0'; row.style.transform = 'scale(0.95)'; row.style.transition = 'opacity 0.2s, transform 0.2s'; setTimeout(() => row.remove(), 200); } }
    static hideWelcome() { const w = document.querySelector('.welcome-message'); if (w) { w.style.opacity = '0'; w.style.transform = 'translateY(10px)'; w.style.transition = 'opacity 0.3s, transform 0.3s'; setTimeout(() => w.remove(), 300); } }
}

class ChatManager {
    constructor() {
        this.currentConvId = ''; this.isProcessing = false; this.pushMode = false;
        this.coLocated = true;
        this.paused = false;
        this.moodFace = '(ᗜ ‸ ᗜ)';   // 她的头像（随心情变）
        this.moveTogether = false;
        this.storyMinutes = 0;
        this.lifeStartDate = '';   // 这段生活的真实起始日（显示真实日期用）
        this.storyTime = '';
        this._clockAt = 0;
        this.messagesContainer = document.getElementById('chatMessages');
        this.inputEl = document.getElementById('messageInput');
        this.btnSend = document.getElementById('btnSend');
        this.btnPushMode = document.getElementById('btnPushMode');
        this.btnPause = document.getElementById('btnPause');
        this.locationTag = document.getElementById('locationTag');
        this.locationPicker = document.getElementById('locationPicker');
        this.sceneDesc = document.getElementById('sceneDesc');
        this.sceneDescOther = document.getElementById('sceneDescOther');
        this.sceneCard = document.getElementById('sceneCard');
        this.welcomeEl = document.querySelector('.welcome-message');
        this._bindEvents();
    }
    _bindEvents() {
        this.btnSend.addEventListener('click', () => this.sendMessage());
        this.inputEl.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); this.sendMessage(); } });
        this.inputEl.addEventListener('input', () => { this.inputEl.style.height = 'auto'; this.inputEl.style.height = Math.min(this.inputEl.scrollHeight, 120) + 'px'; });
        if (this.btnPushMode) this.btnPushMode.addEventListener('click', () => this.togglePushMode());
        const btnSticker = document.getElementById('btnSticker');
        if (btnSticker) btnSticker.addEventListener('click', () => {
            if (window.stickerPanel) window.stickerPanel.toggle();
        });
        if (this.btnPause) this.btnPause.addEventListener('click', (e) => {
            e.stopPropagation();
            this.togglePause();
        });
        // 地点按钮：阻止冒泡，否则会连带触发"点击标题展开/收起近况"
        if (this.locationTag) this.locationTag.addEventListener('click', (e) => {
            e.stopPropagation();
            this._toggleLocationPicker();
        });
        if (this.locationPicker) {
            this.locationPicker.addEventListener('click', (e) => {
                e.stopPropagation();
                const item = e.target.closest('[data-loc]');
                if (!item) return;
                this.moveTo(item.dataset.loc);
                this._toggleLocationPicker(false);
            });
            this.locationPicker.addEventListener('change', (e) => {
                if (e.target && e.target.id === 'moveTogether') {
                    this.moveTogether = !!e.target.checked;
                }
            });
            this.locationPicker.addEventListener('keydown', (e) => {
                if (e.key === 'Escape') { this._toggleLocationPicker(false); return; }
                if (e.target && e.target.id === 'newLocationInput' && e.key === 'Enter') {
                    e.preventDefault();
                    const name = (e.target.value || '').trim();
                    if (!name) return;
                    e.target.value = '';
                    this.moveTo(name);
                    this._toggleLocationPicker(false);
                }
            });
        }
        // 点空白处收起地点列表
        document.addEventListener('click', () => this._toggleLocationPicker(false));
    }
    togglePushMode() {
        this.pushMode = !this.pushMode;
        if (this.pushMode) {
            this.btnPushMode.classList.add('active');
            this.btnSend.classList.add('push-active');
            this.btnPushMode.title = '退出动作模式';
            this.btnPushMode.setAttribute('aria-pressed', 'true');
            this.inputEl.placeholder = '你的动作...（留空＝轻轻碰一下她）';
        } else {
            this.btnPushMode.classList.remove('active');
            this.btnSend.classList.remove('push-active');
            this.btnPushMode.title = '动作模式：做一个动作，不用说话';
            this.btnPushMode.setAttribute('aria-pressed', 'false');
            this._updatePlaceholder();
        }
    }

    // ── 安静一会儿：她不主动来找你；正常聊天不受影响 ──
    async togglePause() {
        this._setPaused(!this.paused);
        const id = this.currentConvId;
        if (!id) return;
        try {
            await authFetch(`/api/pause/${id}`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ paused: this.paused }),
            });
        } catch (e) { /* 本地状态已切换，下一个场景刷新会对齐 */ }
    }
    _setPaused(paused) {
        this.paused = !!paused;
        if (this.btnPause) {
            this.btnPause.classList.toggle('paused', this.paused);
            this.btnPause.title = this.paused
                ? '她安静下来了，点一下让她回来'
                : '安静一会儿：她不会主动找你';
            this.btnPause.setAttribute('aria-label', this.paused ? '让她回来' : '安静一会儿');
            this.btnPause.setAttribute('aria-pressed', this.paused ? 'true' : 'false');
        }
        if (window.emotionAssistant && window.emotionAssistant._startIdlePolling) {
            window.emotionAssistant._startIdlePolling();
        }
    }

    _updatePlaceholder() {
        this.inputEl.placeholder = this.coLocated ? '跟尤夏说点什么...' : '不在同一个地方，发消息给她...';
    }
    _disableInput() { this.inputEl.disabled = true; this.btnSend.disabled = true; if (this.btnPushMode) this.btnPushMode.disabled = true; }
    _enableInput() { this.inputEl.disabled = false; this.btnSend.disabled = false; if (this.btnPushMode) this.btnPushMode.disabled = false; this.inputEl.focus(); }

    // ── 场景 ──
    _updateHeadClock(text) {
        const el = document.getElementById('charClock');
        if (el) el.textContent = text || '';
    }
    /** 对话时间线里的时间分隔：隔了半小时以上或换了天，就插一条真实日期 */
    _maybeTimeDivider(minutes) {
        const m = Number(minutes || 0);
        if (!m) return;
        const last = this._lastTimelineMin || 0;
        const sameDay = Math.floor(m / 1440) === Math.floor(last / 1440);
        if (last && sameDay && (m - last) < 30) return;
        if (last && m < last) return;
        this._lastTimelineMin = m;
        const label = this.lifeStartDate
            ? formatWallClock(m, this.lifeStartDate)
            : formatStoryMinutes(m);
        const div = document.createElement('div');
        div.className = 'time-divider';
        const span = document.createElement('span');
        span.textContent = label;
        div.appendChild(span);
        this.messagesContainer.appendChild(div);
    }
    _applyStoryTime(data) {
        if (!data) return;
        if (data.life_start_date) this.lifeStartDate = data.life_start_date;
        if (typeof data.minutes === 'number') {
            this.storyMinutes = data.minutes;
            this._clockAt = data.sync_at ? data.sync_at * 1000 : Date.now();
        }
        // 优先用真实日期；没有起始日（老数据/极端情况）才退回「第N天」
        const text = data.wall_time
            || (this.storyMinutes ? formatWallClock(this.storyMinutes, this.lifeStartDate) : '')
            || data.content || '';
        if (text) this.storyTime = text;
        this._updateHeadClock(text);
        if (text && window.emotionAssistant && window.emotionAssistant.eventPanel) {
            window.emotionAssistant.eventPanel.updateStoryTime(text);
        }
    }

    async loadScene() {
        if (!this.currentConvId) return;
        try {
            const res = await authFetch(`/api/scene/${this.currentConvId}`);
            if (!res.ok) return;
            this.applyScene(await res.json());
        } catch (e) {}
    }
    applyScene(scene) {
        if (!scene) return;
        this.coLocated = !!scene.co_located;
        if (scene.life_start_date) this.lifeStartDate = scene.life_start_date;
        if (typeof scene.story_minutes === 'number') {
            this.storyMinutes = scene.story_minutes;
            this._clockAt = scene.sync_at ? scene.sync_at * 1000 : Date.now();
        }
        // 她的心情 → 手机里的颜文字头像
        if (scene.mood_face) {
            this.moodFace = scene.mood_face;
            if (window.phonePanel) window.phonePanel.setMood(scene.mood_face);
        }
        if (typeof scene.paused === 'boolean' && scene.paused !== this.paused) {
            this._setPaused(scene.paused);
        }
        const yuxiaLoc = scene.location || '';
        const playerLoc = scene.player_location || yuxiaLoc;
        if (this.locationTag) {
            this.locationTag.textContent = this.coLocated
                ? yuxiaLoc
                : `${yuxiaLoc}（你在${playerLoc}）`;
        }
        // 场景描写严格按"谁在哪"来取：分开时两边都列出来。
        // 以前两边都取 player_description，缺了就退回 description（她的地点），
        // 于是站在厨房却读到客厅的描写，看起来像"不知道我们不在一个地方"。
        if (this.sceneDesc) {
            if (this.coLocated) {
                this.sceneDesc.textContent = scene.player_description || scene.description
                    || '（正在看看周围…）';
                if (this.sceneDescOther) this.sceneDescOther.style.display = 'none';
            } else {
                this.sceneDesc.textContent = `你在${playerLoc}：`
                    + (scene.player_description || '（正在看看周围…）');
                if (this.sceneDescOther) {
                    this.sceneDescOther.textContent = `尤夏在${yuxiaLoc}：`
                        + (scene.yuxia_description || '（正在看看周围…）');
                    this.sceneDescOther.style.display = 'block';
                }
            }
            if (this.sceneCard) this.sceneCard.style.display = 'block';
        }
        if (scene.locations && this.locationPicker) {
            const items = scene.locations
                .map(name => `<li data-loc="${this._e(name)}"${name === playerLoc ? ' class="current"' : ''}>${this._e(name)}</li>`)
                .join('');
            // 在一起的时候可以"带她一起走"
            const together = this.coLocated
                ? `<li class="together-toggle"><label>` +
                  `<input type="checkbox" id="moveTogether"${this.moveTogether ? ' checked' : ''}>` +
                  `<span>带尤夏一起去</span></label></li>`
                : '';
            this.locationPicker.innerHTML = together + items +
                '<li class="new-loc"><input id="newLocationInput" placeholder="去没去过的地方…" ' +
                'maxlength="20" autocomplete="off"></li>';
        }
        if (scene.wall_time || scene.story_time) {
            const label = scene.wall_time
                || (typeof scene.story_minutes === 'number'
                    ? formatWallClock(scene.story_minutes, this.lifeStartDate)
                    : scene.story_time);
            this.storyTime = label;
            this._updateHeadClock(label);
            if (window.emotionAssistant && window.emotionAssistant.eventPanel) {
                window.emotionAssistant.eventPanel.updateStoryTime(label);
            }
        }
        this._updatePlaceholder();

        // 环境描写在后台生成：拿到 pending 就稍后重取（最多 6 次，避免无限轮询）
        if (scene.pending) {
            this._sceneRetries = (this._sceneRetries || 0) + 1;
            if (this._sceneRetries <= 6) {
                clearTimeout(this._sceneRetryTimer);
                this._sceneRetryTimer = setTimeout(() => this.loadScene(), 1800);
            }
        } else {
            this._sceneRetries = 0;
            clearTimeout(this._sceneRetryTimer);
        }
    }
    async _toggleLocationPicker(force) {
        if (!this.locationPicker) return;
        const wantShow = force === undefined
            ? this.locationPicker.style.display !== 'block'
            : force;
        if (!wantShow) {
            this.locationPicker.style.display = 'none';
            return;
        }
        // 还没有会话时先建一个，否则拿不到地点列表（之前会弹出空下拉）
        if (!this.currentConvId) await this.ensureConversation();
        if (this.locationPicker.children.length === 0) {
            // 首次打开要生成场景描写，先给个反馈，别让用户以为没反应
            this.locationPicker.innerHTML = '<li class="loading">正在看看周围…</li>';
            this.locationPicker.style.display = 'block';
            await this.loadScene();
        }
        this.locationPicker.style.display = 'block';
    }

    /** 记住当前会话：刷新页面后还能回到这段日子 */
    _rememberConv(convId) {
        try {
            if (convId) localStorage.setItem('yuxia_current_conv', convId);
            else localStorage.removeItem('yuxia_current_conv');
        } catch (e) {}
    }

    async ensureConversation() {
        if (this.currentConvId) return this.currentConvId;
        try {
            // 新会话默认继承上一段生活：家、人、记忆、近况和时钟都接着来。
            // 如果玩家是在某段旧日子上点「新会话」，就接着那一段（而不是最近那段）。
            const body = {};
            if (this._lifeSource) body.from_conversation_id = this._lifeSource;
            this._lifeSource = '';
            const res = await authFetch('/api/history/new', {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(body),
            });
            const data = await res.json();
            if (data && data.id) {
                this.currentConvId = data.id;
                this._rememberConv(data.id);
                if (window.emotionAssistant) window.emotionAssistant.onConvIdChange(data.id);
            }
        } catch (e) {}
        return this.currentConvId;
    }

    _setSceneLoading(on) {
        if (!this.sceneCard || !this.sceneDesc) return;
        if (on) {
            this.sceneCard.style.display = 'block';
            this.sceneDesc.textContent = '正在走过去…';
        }
    }

    async moveTo(name) {
        if (!name) return;
        if (!this.currentConvId) await this.ensureConversation();
        if (!this.currentConvId) return;
        // 勾了"带尤夏一起去"就两人一起走（异地时这个勾选无效）
        const both = this.moveTogether && this.coLocated;
        this._setSceneLoading(true);
        try {
            const res = await authFetch(`/api/move/${this.currentConvId}`, {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ who: both ? 'both' : 'player', location: name }),
            });
            if (!res.ok) return;
            const data = await res.json();
            this.applyScene(data);
            // 真的换了地方才留一句旁白：她自己也会看到这条转场
            const to = data.player_location;
            if (to && data.from_player_location && data.from_player_location !== to) {
                this._addWorldNarration(
                    both ? `你和尤夏一起走到了${to}` : `你走到了${to}`, 'low');
            }
            // 近况面板同步刷新：换了地方，近况里立刻能看到，不用等下一轮
            if (window.emotionAssistant && window.emotionAssistant.eventPanel) {
                window.emotionAssistant.eventPanel.applyData({ events: data.events || [] });
            }
        } catch (e) {
        } finally {
            this._setSceneLoading(false);
        }
    }

    async sendMessage(forceChannel, sticker) {
        const message = sticker ? '' : this.inputEl.value.trim();
        if (this.isProcessing) return;
        if (!sticker && !message) return;
        if (!this.currentConvId) {
            // 没有当前会话时，先走 /api/history/new 建一段「生活继续」的新会话
            // （继承家、人、记忆、近况和时钟），而不是让 /api/chat 悄悄另起一个平行世界
            await this.ensureConversation();
            if (!this.currentConvId) return;
        }
        this._lastRenderedCount = 0;
        this._renderedObjects = 0;
        this._lastChannel = forceChannel || (this.coLocated ? 'chat' : 'phone');
        this.isProcessing = true; this._disableInput();
        if (!sticker) {
            this.inputEl.value = ''; this.inputEl.style.height = 'auto';
        }
        if (this.welcomeEl) { AnimationEngine.hideWelcome(); this.welcomeEl = null; }
        // 动作模式：这一轮玩家做一件事（旁白），不是说话
        const displayMsg = this.pushMode
            ? (message ? `（青梅${message}）` : '（青梅轻轻碰了碰尤夏。）')
            : message;
        const serverMsg = this.pushMode ? `/动作 ${message}` : message;
        const isPushCmd = this.pushMode;
        if (this.pushMode) this.togglePushMode();
        const viaPhone = forceChannel === 'phone' || !this.coLocated;
        // 离上一段对话隔了很久：先插一条真实时间，别让时间悄悄跳过去
        if (!viaPhone && this.storyMinutes) this._maybeTimeDivider(this.storyMinutes);
        if (sticker) {
            // 发表情包：本机先渲染成图片，她的回应照常走流式
            if (viaPhone) {
                if (window.phonePanel) {
                    window.phonePanel.pushSticker(sticker.url);
                    window.phonePanel.showTyping();
                }
            } else {
                this._addStickerBubble(sticker.url, 'me');
            }
        } else if (viaPhone) {
            if (window.phonePanel) {
                window.phonePanel.push('user', displayMsg, false);
                window.phonePanel.showTyping();
            }
        } else {
            this._addUserText(displayMsg);
        }
        AnimationEngine.showThinking(this.messagesContainer);
        try {
            const payload = { conversation_id: this.currentConvId };
            if (sticker) payload.sticker = sticker.path;
            else payload.message = serverMsg;
            if (forceChannel) payload.channel = forceChannel;
            const response = await authFetch('/api/chat', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            const reader = response.body.getReader(); const decoder = new TextDecoder();
            let fullText = '', atmData = null;
            AnimationEngine.hideThinking();

            while (true) {
                const { done, value } = await reader.read();
                if (done) break;
                for (const line of decoder.decode(value, { stream: true }).split('\n')) {
                    if (!line.startsWith('data: ')) continue;
                    try {
                        const data = JSON.parse(line.slice(6));
                        if (data.type === 'conv_id') {
                            this.currentConvId = data.id;
                            this._rememberConv(data.id);
                            if (window.emotionAssistant) window.emotionAssistant.onConvIdChange(data.id);
                        } else if (data.type === 'chunk') {
                            fullText += data.content;
                            this._renderStreamingJSON(fullText);
                        } else if (data.type === 'story_time') {
                            this._applyStoryTime(data);
                        } else if (data.type === 'yuxia_action') {
                            if (data.content) this._addYuxiaAction(data.content);
                        } else if (data.type === 'npc_phone') {
                            if (window.phonePanel) window.phonePanel.push(
                                'assistant', data.content, true, data.name || '');
                        } else if (data.type === 'scene_changed' && data.scene) {
                            this.applyScene(data.scene);
                        } else if (data.type === 'done') {
                            if (data.channel) this._lastChannel = data.channel;
                            atmData = { conv_id: data.conv_id, msg_count: data.msg_count, is_push_cmd: data.is_push_cmd || isPushCmd };
                        }
                    } catch (e) {}
                }
            }

            this._finalizeStreamingJSON(fullText);

            if (atmData) {
                // 暂停时只刷新场景，不推进世界
                if (this.paused) this.loadScene();
                else this._fetchAtmosphere(atmData.conv_id, atmData.msg_count, atmData.is_push_cmd);
            }
        } catch (error) {
            AnimationEngine.hideThinking();
            if (window.phonePanel) window.phonePanel.hideTyping();
            this._addBubble('assistant', `Error: ${error.message}`);
            this.isProcessing = false; this._enableInput();
            return;
        }
        this.isProcessing = false; this._enableInput();
        this.loadScene();
        if (window.emotionAssistant && window.emotionAssistant.historyManager) window.emotionAssistant.historyManager.loadHistory();
    }

    // ── JSON 流式渲染 ──
    _lastRenderedCount = 0;
    _renderedObjects = 0;
    _lastChannel = 'chat';

    _renderStreamingJSON(fullText) {
        const lines = fullText.split('\n').filter(l => l.trim());
        // 只推进到"成功解析"的最后一行：遇到半个 JSON 就停下，等下一个 chunk
        while (this._lastRenderedCount < lines.length) {
            const trimmed = lines[this._lastRenderedCount].trim();
            if (!trimmed.startsWith('{')) {
                this._lastRenderedCount++;
                continue;
            }
            let obj = null;
            try {
                obj = JSON.parse(trimmed);
            } catch (e) {
                // 可能是中文引号，或者还没收到完整对象
                try {
                    obj = JSON.parse(this._normalizeQuotes(trimmed));
                } catch (e2) {
                    break;
                }
            }
            this._renderJSONObject(obj);
            this._renderedObjects++;
            this._lastRenderedCount++;
        }
    }

    _finalizeStreamingJSON(fullText) {
        // 先把流式阶段卡住的部分补上
        this._renderStreamingJSON(fullText);

        let rendered = this._renderedObjects;

        // 模型把 JSON 折成多行时，按括号配对整段提取后补渲染
        if (rendered === 0 && fullText.trim()) {
            const objs = this._extractJSONObjects(fullText);
            objs.forEach(obj => this._renderJSONObject(obj));
            rendered = objs.length;
            this._renderedObjects += objs.length;
        }

        // 最终兜底：模型没按 JSON 输出（例如思考模式跑偏、纯文本回复、API 报错），
        // 按当前通道原样展示，绝不能让消息"静默消失"
        if (rendered === 0 && fullText.trim()) {
            const text = unwrapStructured(fullText.trim());
            const toPhone = this._lastChannel === 'phone' || !this.coLocated;
            if (toPhone && window.phonePanel) {
                window.phonePanel.push('assistant', text, true);
            } else {
                this._addBubble('assistant', text);
            }
        }
        document.querySelectorAll('.stream-temp').forEach(el => el.classList.remove('stream-temp'));
        if (window.phonePanel) window.phonePanel.hideTyping();
    }

    // 模型偶尔用中文引号/中文冒号当 JSON 语法（{“对白”：“……”}），掰回英文再解析
    _normalizeQuotes(s) {
        return (s || '').replace(/[“”]/g, '"').replace(/(?<=")\s*[：:]\s*/g, ': ');
    }

    _extractJSONObjects(text) {
        const out = [];
        const scan = (s) => {
            let depth = 0, start = -1, inStr = false, esc = false;
            for (let i = 0; i < s.length; i++) {
                const ch = s[i];
                if (inStr) {
                    if (esc) esc = false;
                    else if (ch === '\\') esc = true;
                    else if (ch === '"') inStr = false;
                    continue;
                }
                if (ch === '"') { inStr = true; continue; }
                if (ch === '{') { if (depth === 0) start = i; depth++; }
                else if (ch === '}') {
                    depth--;
                    if (depth === 0 && start >= 0) {
                        try { out.push(JSON.parse(s.slice(start, i + 1))); } catch (e) { /* 忽略损坏片段 */ }
                        start = -1;
                    }
                }
            }
        };
        scan(text);
        if (out.length === 0) scan(this._normalizeQuotes(text));   // 中文引号的退化写法
        return out;
    }

    _renderJSONObject(obj) {
        // 主页面只呈现「对白」和「表情包」；动作与神态由系统的场景描写负责
        if (obj["对白"]) {
            // 一句话一个气泡：模型偶尔把两句写进一条 JSON，也不能挤成一个长条
            splitBubbles(obj["对白"]).forEach((line) => {
                this._addHerBubble(line, obj["心情"], true);
            });
        }

        // 手机消息：不进主页面，交给手机面板并亮红点。
        // 带「说话人」的是妈妈/店员这类第三人发的，不是她说的，气泡上要带名字。
        if (obj["消息"]) {
            const speaker = String(obj["说话人"] || '').trim();
            splitBubbles(obj["消息"], 40, 4).forEach((line) => {
                if (window.phonePanel) window.phonePanel.push('assistant', line, false, speaker);
            });
        }

        // 表情包
        if (obj["表情包"]) {
            String(obj["表情包"]).split(/[,，]/).filter(Boolean).forEach(name => this._addSticker(name.trim()));
        }

        AnimationEngine.scrollToBottom(this.messagesContainer);
    }

    // ── 异步生活侧更新（她的动作、偶发小事、近况与生活记忆） ──
    async _fetchAtmosphere(convId, msgCount, isPushCmd) {
        let notesDirty = false;
        let eventsDirty = false;
        const refreshPanel = () => {
            if (window.emotionAssistant && window.emotionAssistant.eventPanel) {
                window.emotionAssistant.eventPanel.refresh(convId);
            }
        };
        try {
            const response = await authFetch(`/api/atmosphere/${convId}`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ msg_count: msgCount, is_push_cmd: isPushCmd })
            });
            if (!response.ok) return;
            const reader = response.body.getReader(); const decoder = new TextDecoder();
            while (true) {
                const { done, value } = await reader.read();
                if (done) break;
                for (const line of decoder.decode(value, { stream: true }).split('\n')) {
                    if (!line.startsWith('data: ')) continue;
                    try {
                        const data = JSON.parse(line.slice(6));
                        if (data.type === 'location') {
                            this.locationTag.textContent = data.content;
                        } else if (data.type === 'npc') {
                            this._addNpcBubble(data.name, data.content);
                        } else if (data.type === 'yuxia_state') {
                            this._renderYuxiaState(data.content);
                        } else if (data.type === 'yuxia_action') {
                            this._addYuxiaAction(data.content);
                        } else if (data.type === 'scene_changed' && data.scene) {
                            this.applyScene(data.scene);
                            eventsDirty = true;
                        } else if (data.type === 'autonomy') {
                            // 尤夏自己开口 / 发消息 / 换地方 / 动手做点什么
                            if (data.action === 'move') {
                                this._addWorldNarration(data.content || '尤夏走开了', 'low');
                                this.loadScene();
                                eventsDirty = true;
                            } else if (data.action === 'lead') {
                                // 她拉着你一起换地方
                                this._addWorldNarration(data.content || '尤夏拉着你走了', 'low');
                                this.loadScene();
                                eventsDirty = true;
                            } else if (data.action === 'act') {
                                if (data.content) this._addYuxiaAction(data.content);
                            } else if (data.channel === 'phone' || !this.coLocated) {
                                if (window.phonePanel) window.phonePanel.push('assistant', data.content, true);
                            } else {
                                this._addBubble('assistant', data.content);
                            }
                        } else if (data.type === 'world_narration') {
                            this._addWorldNarration(data.content, data.intensity || 'low');
                            eventsDirty = true;
                        } else if (data.type === 'story_time') {
                            this._applyStoryTime(data);
                            // 时间跳跃时给一条提示，让玩家知道时间被推进了
                            if (data.jump && data.jump !== 'NONE' && data.from && data.to) {
                                this._addWorldNarration(`时间流转：${data.from} → ${data.to}`, 'low');
                            }
                        } else if (data.type === 'life_notes') {
                            // 她刚记住了些新的事：把「她记着的事」重新取一遍
                            notesDirty = true;
                        } else if (data.type === 'event_update') {
                            if (window.emotionAssistant && window.emotionAssistant.eventPanel) {
                                window.emotionAssistant.eventPanel.applyData({ events: data.events || [] });
                            }
                            eventsDirty = false;
                        } else if (data.type === 'event_organizing') {
                            // 旧版生成器提示：v19 不再往聊天里写「事件生成中…」，直接忽略
                        } else if (data.type === 'done') {
                            if (notesDirty || eventsDirty) refreshPanel();
                        }
                    } catch (e) {}
                }
            }
        } catch (e) {}
    }

    // ── 渲染方法 ──
    _addBubble(role, content, isStream) {
        const isNote = role === 'narration';
        // 她的「动作」有单独的样式；玩家的动作（「（青梅……）」）也不是世界事件
        if (role === 'assistant' && !isNote) return this._addHerBubble(content, null, isStream);
        const isPlayerAction = role === 'player-action';
        const row = document.createElement('div');
        row.className = isPlayerAction ? 'message-row player-action-row'
            : (isNote ? 'message-row narration-row' : `message-row ${role}`);
        if (isStream) row.classList.add('stream-temp');
        const bubble = document.createElement('div');
        bubble.className = isPlayerAction ? 'player-action'
            : (isNote ? 'scene-note' : 'message-bubble');
        bubble.textContent = (role === 'user' || isNote || isPlayerAction) ? content : stripSpeakerPrefix(content);
        row.appendChild(bubble);
        this.messagesContainer.appendChild(row);
        AnimationEngine.slideIn(row);
        AnimationEngine.scrollToBottom(this.messagesContainer);
        return bubble;
    }

    /** 这句话是玩家的动作旁白（「（青梅把窗关上。）」），不是世界事件 */
    _isPlayerAction(text) {
        const t = (text || '').trim();
        return /^[（(]青梅/.test(t);
    }

    /** 渲染玩家消息：动作旁白 / 普通消息 */
    _addUserText(text) {
        if (this._isPlayerAction(text)) return this._addBubble('player-action', text);
        return this._addBubble(this._looksLikeSceneNote(text) ? 'narration' : 'user', text);
    }

    /** 她说的话：气泡左边挂一个颜文字头像（当面也显示，头像跟着心情变）
     *
     * 头像用固定宽度的格子，气泡才会排成一列；连着说几句时只有第一句露脸，
     * 后面几句留一个看不见的空格，位置照样对齐（不然一屏全是脸，很吵）。
     */
    _herRow(extraClass) {
        const row = document.createElement('div');
        row.className = 'message-row assistant her-row' + (extraClass ? ' ' + extraClass : '');
        const prev = this.messagesContainer.lastElementChild;
        const grouped = !!(prev && prev.classList.contains('her-row'));
        const face = this.moodFace || '(ᗜ ‸ ᗜ)';
        const avatar = document.createElement('span');
        avatar.className = 'chat-avatar' + (grouped ? ' chat-avatar-ghost' : '');
        avatar.textContent = grouped ? '' : face;
        avatar.dataset.face = face;
        row.appendChild(avatar);
        return row;
    }

    _addHerBubble(text, mood, isStream) {
        const row = this._herRow(isStream ? 'stream-temp' : '');
        const face = moodFace(mood);
        const avatar = row.querySelector('.chat-avatar');
        if (face && avatar && !avatar.classList.contains('chat-avatar-ghost')) {
            avatar.textContent = face;
        }
        const bubble = document.createElement('div');
        bubble.className = 'message-bubble';
        bubble.textContent = protectKaomoji(stripSpeakerPrefix(text));
        row.appendChild(bubble);
        this.messagesContainer.appendChild(row);
        AnimationEngine.slideIn(row);
        AnimationEngine.scrollToBottom(this.messagesContainer);
        return bubble;
    }

    // NPC 的话单独一种气泡：带名字，颜色更淡，一眼看得出不是尤夏说的
    _addNpcBubble(name, text) {
        const row = document.createElement('div');
        row.className = 'message-row assistant npc-row';
        const bubble = document.createElement('div');
        bubble.className = 'message-bubble npc-bubble';
        bubble.innerHTML = `<span class="npc-name">${this._e(name || '路人')}</span>` +
                           `<span class="npc-text">${this._e(text || '')}</span>`;
        row.appendChild(bubble);
        this.messagesContainer.appendChild(row);
        AnimationEngine.slideIn(row);
        AnimationEngine.scrollToBottom(this.messagesContainer);
        return bubble;
    }

    _addMessageBubble(content) {
        // 兼容旧数据：以前存在主聊天里的手机消息，直接丢给手机面板
        if (window.phonePanel) window.phonePanel.push('assistant', content, false);
    }

    async _addSticker(emotion) {
        // 后端按「情绪词 → 表情包标签/语义」匹配，前端只负责渲染
        const wrapper = this._herRow('sticker-row');
        const holder = document.createElement('div');
        holder.className = 'sticker-holder';
        holder.innerHTML = `<div class="sticker-fallback">[${this._e(emotion)}]</div>`;
        wrapper.appendChild(holder);
        this.messagesContainer.appendChild(wrapper);
        AnimationEngine.scrollToBottom(this.messagesContainer);

        try {
            const res = await fetch(`/api/stickers/match?q=${encodeURIComponent(emotion)}&k=3`);
            const data = await res.json();
            const pick = (data.matches || [])[0];
            if (!pick || !pick.url) return;  // 没有素材就保留文字兜底

            const img = document.createElement('img');
            img.className = 'sticker-img';
            img.src = pick.url;
            img.alt = pick.emotion || emotion;
            img.title = [pick.emotion, pick.tags].filter(Boolean).join(' / ') || emotion;
            img.onerror = () => { /* 保持文字兜底 */ };
            img.onload = () => {
                holder.innerHTML = '';
                holder.appendChild(img);
                AnimationEngine.fadeIn(img);
                AnimationEngine.scrollToBottom(this.messagesContainer);
            };
        } catch (e) {
            // 静默失败，保留文字兜底
        }
    }

    /** 直接渲染一张表情包图片（玩家发表情包，或历史回放） */
    _addStickerBubble(url, who = 'me') {
        if (!url) return;
        const wrapper = who === 'me'
            ? Object.assign(document.createElement('div'),
                            { className: 'message-row user sticker-row' })
            : this._herRow('sticker-row');
        const img = document.createElement('img');
        img.className = 'sticker-img';
        img.src = url;
        img.alt = '表情包';
        img.onload = () => AnimationEngine.scrollToBottom(this.messagesContainer);
        wrapper.appendChild(img);
        this.messagesContainer.appendChild(wrapper);
        AnimationEngine.fadeIn(img);
        AnimationEngine.scrollToBottom(this.messagesContainer);
    }

    // 自主行动 act：模型写的是"她在做什么"，补上主语后再当旁白渲染
    _asYuxiaAction(text) {
        let t = (text || '').trim();
        if (!t) return '尤夏动了动。';
        if (/^我/.test(t)) return '她' + t.slice(1);          // 第一人称兜底
        return /^(她|尤夏)/.test(t) ? t : `尤夏${t}`;
    }

    _addWorldNarration(text, intensity, label = '日常') {
        const wrapper = document.createElement('div');
        wrapper.className = `world-narration ${intensity === 'medium' ? 'medium' : ''}`.trim();
        wrapper.dataset.label = label;
        // 连续的同类旁白只保留第一个标签，避免一屏三个「— 日常 —」
        const prev = this.messagesContainer.lastElementChild;
        if (prev && prev.classList.contains('world-narration') && prev.dataset.label === label) {
            wrapper.classList.add('cont');
        }
        wrapper.innerHTML = `<div class="world-narration-inner"><div class="world-narration-label">— ${label} —</div><div class="world-narration-text">${text}</div></div>`;
        this.messagesContainer.appendChild(wrapper);
        AnimationEngine.scrollToBottom(this.messagesContainer);
    }

    async loadConversation(convId) {
        this.currentConvId = convId;
        this._lifeSource = '';
        this._rememberConv(convId);
        this._lastRenderedCount = 0;
        this._lastTimelineMin = 0;
        this.messagesContainer.innerHTML = '';
        try {
            const res = await authFetch(`/api/history/${convId}`);
            const data = await res.json();
            if (data.life_start_date) this.lifeStartDate = data.life_start_date;
            if (data.wall_time) {
                this.storyTime = data.wall_time;
                this._updateHeadClock(data.wall_time);
            }
            const msgs = (data.messages || []).filter(m => (m.channel || 'chat') !== 'phone');
            const chatOnly = msgs.filter(m => (m.channel || 'chat') !== 'state');
            if (chatOnly.length > 0) {
                msgs.forEach((msg) => {
                    if (Number(msg.story_minutes) > 0) this._maybeTimeDivider(msg.story_minutes);
                    const ch = msg.channel || 'chat';
                    if (ch === 'state') {
                        this._renderYuxiaState(msg.content);   // 只保留最后一条神态描写
                    } else if (ch === 'action') {
                        this._addYuxiaAction(msg.content);     // 动作逐条按位置显示
                    } else if (ch === 'npc') {
                        let name = '路人', text = msg.content;
                        try {
                            const o = JSON.parse(msg.content);
                            if (o && o.text) { name = o.name || name; text = o.text; }
                        } catch (e) {}
                        this._addNpcBubble(name, text);
                    } else if (msg.role === 'user') {
                        const st = stickerMessageOf(msg.content);
                        if (st) this._addStickerBubble(st.url, 'me');
                        else this._addUserText(msg.content);
                    } else {
                        this._parseAndRenderHistory(msg.content);
                    }
                });
            } else {
                this._showWelcome();
            }
            if (window.phonePanel) window.phonePanel.setMessages(data.phone || [], data.unread || 0);
            if (data.location) {
                this.applyScene({
                    location: data.location,
                    player_location: data.player_location,
                    co_located: data.co_located,
                    story_time: data.story_time,
                    wall_time: data.wall_time,
                    life_start_date: data.life_start_date,
                    story_minutes: data.story_minutes,
                    sync_at: data.sync_at,
                });
            }
            this.loadScene();
            // 近况面板：她记着的事 + 真实发生过的近况；旧会话不再自动调 /api/events/init
            if (window.emotionAssistant && window.emotionAssistant.eventPanel) {
                window.emotionAssistant.eventPanel.applyData({
                    story_time: data.wall_time || data.story_time,
                    events: data.events || [],
                    life_notes: data.life_notes || null,
                });
            }
        } catch (e) {
            this._showWelcome();
            if (window.emotionAssistant && window.emotionAssistant.eventPanel) {
                window.emotionAssistant.eventPanel.clear();
            }
        }
        AnimationEngine.scrollToBottom(this.messagesContainer);
    }

    _looksLikeSceneNote(text) {
        return /^（.*）$/.test((text || '').trim());
    }

    _parseAndRenderHistory(content) {
        const lines = content.split('\n').filter(l => l.trim());
        let parsedAny = false;
        for (const line of lines) {
            const trimmed = line.trim();
            if (!trimmed.startsWith('{')) continue;
            try {
                const obj = JSON.parse(this._normalizeQuotes(trimmed));
                if (obj["对白"]) {
                    splitBubbles(obj["对白"]).forEach((line) => this._addHerBubble(line, obj["心情"]));
                }
                if (obj["消息"] && window.phonePanel) {
                    splitBubbles(obj["消息"], 40, 4).forEach((line) =>
                        window.phonePanel.push('assistant', line, false, String(obj["说话人"] || '').trim()));
                }
                if (obj["表情包"]) {
                    String(obj["表情包"]).split(/[,，]/).filter(Boolean)
                        .forEach(name => this._addSticker(name.trim()));
                }
                parsedAny = true;
            } catch (e) {}
        }
        // 兜底：存下来的就是一整段 JSON（历史遗留），把里面的文本拆出来显示
        if (!parsedAny) this._addBubble('assistant', unwrapStructured(content));
    }

    newConversation() {
        // 新会话 = 生活继续：只把聊天翻到新的一页，家、人、记忆和近况都还在。
        // 记住刚才在看的是哪一段生活：如果它是某段旧日子，就从那一段继续。
        if (this.currentConvId) this._lifeSource = this.currentConvId;
        this.currentConvId = '';
        this._rememberConv('');
        this.storyMinutes = 0; this._clockAt = 0; this.lifeStartDate = '';
        this._lastTimelineMin = 0;
        this.messagesContainer.innerHTML = '';
        this.coLocated = true;
        this._setPaused(false);
        this._updateHeadClock('');
        if (this.sceneCard) this.sceneCard.style.display = 'none';
        if (window.phonePanel) window.phonePanel.setMessages([], 0);
        this._showWelcome();
        if (window.emotionAssistant && window.emotionAssistant.eventPanel) {
            window.emotionAssistant.eventPanel.clear();
            window.emotionAssistant.eventPanel.updateStoryTime('今天');
        }
        this.inputEl.focus();
    }

    _e(s) { const d = document.createElement('div'); d.textContent = s == null ? '' : s; return d.innerHTML; }

    /** 她的动作：带她的小头像和名字，一眼看得出这是尤夏做的，不是世界旁白 */
    _addYuxiaAction(text) {
        if (!text) return;
        // 自主行动那边的 text 自带主语（「尤夏把水杯推过去」），名字已经在标签上，去掉重复
        const body = String(text).trim().replace(/^尤夏[，,、\s]*/, '');
        const row = this._herRow('yuxia-action-row');
        // 动作前面是她说的话时，_herRow 会把头像留空；动作要一直看得见是她做的
        const avatar = row.querySelector('.chat-avatar');
        if (avatar) {
            avatar.classList.remove('chat-avatar-ghost');
            avatar.textContent = this.moodFace || '(ᗜ ‸ ᗜ)';
        }
        const box = document.createElement('div');
        box.className = 'yuxia-action';
        box.innerHTML = '<span class="yuxia-action-name">尤夏</span>'
            + `<span class="yuxia-action-text">${this._e(body)}</span>`;
        row.appendChild(box);
        this.messagesContainer.appendChild(row);
        AnimationEngine.slideIn(row);
        AnimationEngine.scrollToBottom(this.messagesContainer);
    }

    _renderYuxiaState(text) {
        if (!text) return;
        document.querySelectorAll('.yuxia-state-row').forEach(el => el.remove());
        const row = document.createElement('div');
        row.className = 'message-row yuxia-state-row';
        const box = document.createElement('div');
        box.className = 'yuxia-state';
        box.textContent = text;
        row.appendChild(box);
        this.messagesContainer.appendChild(row);
        AnimationEngine.fadeIn(box);
        AnimationEngine.scrollToBottom(this.messagesContainer);
    }

    _showWelcome() {
        this.welcomeEl = document.createElement('div');
        this.welcomeEl.className = 'welcome-message';
        this.welcomeEl.innerHTML = `<svg class="welcome-icon" viewBox="0 0 64 64" width="56" height="56" fill="none" stroke="#6366f1" stroke-width="2.5" stroke-linecap="round"><path d="M32 8C19 8 8 17 8 28c0 10 8 17 16 19v9l10-8c12 0 22-9 22-20S45 8 32 8z"/><circle cx="22" cy="28" r="2.5" fill="#6366f1"/><circle cx="42" cy="28" r="2.5" fill="#6366f1"/></svg>`;
        this.messagesContainer.appendChild(this.welcomeEl);
    }
}

// ── EventPanel / HistoryManager / UIController ──

/** 手机面板：所有手机通道消息都在这里，主聊天页不出现
 *  面板是可拖动、可缩放的浮动窗口（位置/尺寸记在本机 localStorage） */
class PhonePanel {
    constructor() {
        this.btn = document.getElementById('btnPhone');
        this.badge = document.getElementById('phoneBadge');
        this.overlay = document.getElementById('phoneOverlay');
        this.shell = document.getElementById('phoneShell');
        this.header = document.getElementById('phoneHeader');
        this.resizeHandle = document.getElementById('phoneResize');
        this.list = document.getElementById('phoneList');
        this.input = document.getElementById('phoneInput');
        this.btnSend = document.getElementById('phoneSend');
        this.btnClose = document.getElementById('phoneClose');
        this.messages = [];
        this.unread = 0;
        this.isOpen = false;
        this.moodFace = '';   // 她的头像（颜文字），随心情变
        this._win = null;
        this._bind();
        this._initWindow();
    }
    _bind() {
        if (this.btn) this.btn.addEventListener('click', () => this.toggle());
        if (this.btnClose) this.btnClose.addEventListener('click', () => this.close());
        if (this.btnSend) this.btnSend.addEventListener('click', () => this.send());
        if (this.input) {
            this.input.addEventListener('keydown', (e) => {
                if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); this.send(); }
            });
        }
        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape' && this.isOpen) this.close();
        });
    }

    // ── 浮动窗口：拖动 / 缩放 / 位置记忆 ──
    _initWindow() {
        if (!this.shell) return;
        const saved = this._loadWindow();
        this._applyWindow(saved || this._defaultWindow());
        this._bindDrag();
        this._bindResize();
        window.addEventListener('resize', () => {
            if (!this.isOpen) return;
            this._applyWindow(this._clamp(this._currentWindow()));
        });
    }
    _defaultWindow() {
        const w = 340, h = Math.min(480, window.innerHeight - 120);
        return {
            left: Math.max(12, window.innerWidth - w - 48),
            top: 72,
            width: w,
            height: Math.max(260, h),
        };
    }
    _loadWindow() {
        try {
            const raw = localStorage.getItem('yuxia_phone_win');
            if (!raw) return null;
            const d = JSON.parse(raw);
            if (!d || typeof d.left !== 'number') return null;
            return d;
        } catch (e) { return null; }
    }
    _saveWindow(win) {
        try { localStorage.setItem('yuxia_phone_win', JSON.stringify(win)); } catch (e) {}
    }
    _currentWindow() {
        return {
            left: parseFloat(this.shell.style.left) || 16,
            top: parseFloat(this.shell.style.top) || 72,
            width: parseFloat(this.shell.style.width) || 340,
            height: parseFloat(this.shell.style.height) || 480,
        };
    }
    // 不让窗口跑出视口（留 8px 边距），宽高也不超过视口
    _clamp(win) {
        const margin = 8;
        const vw = window.innerWidth, vh = window.innerHeight;
        const width = Math.min(Math.max(260, win.width), Math.max(260, vw - margin * 2));
        const height = Math.min(Math.max(220, win.height), Math.max(220, vh - margin * 2));
        const left = Math.min(Math.max(margin, win.left), Math.max(margin, vw - width - margin));
        const top = Math.min(Math.max(margin, win.top), Math.max(margin, vh - height - margin));
        return { left, top, width, height };
    }
    _applyWindow(win) {
        const w = this._clamp(win);
        this._win = w;
        this.shell.style.left = w.left + 'px';
        this.shell.style.top = w.top + 'px';
        this.shell.style.width = w.width + 'px';
        this.shell.style.height = w.height + 'px';
    }
    _bindDrag() {
        if (!this.header) return;
        let start = null;
        const onMove = (e) => {
            if (!start) return;
            const win = {
                ...start.win,
                left: start.win.left + (e.clientX - start.x),
                top: start.win.top + (e.clientY - start.y),
            };
            this._applyWindow(win);
            e.preventDefault();
        };
        const onUp = () => {
            if (!start) return;
            start = null;
            this.shell.classList.remove('dragging');
            this._saveWindow(this._currentWindow());
            window.removeEventListener('pointermove', onMove);
            window.removeEventListener('pointerup', onUp);
        };
        this.header.addEventListener('pointerdown', (e) => {
            if (e.target.closest('button')) return;   // 别把关闭按钮当拖拽区
            if (window.innerWidth <= 768) return;     // 手机上不浮动
            start = { x: e.clientX, y: e.clientY, win: this._currentWindow() };
            this.shell.classList.add('dragging');
            window.addEventListener('pointermove', onMove);
            window.addEventListener('pointerup', onUp);
            e.preventDefault();
        });
    }
    _bindResize() {
        if (!this.resizeHandle) return;
        let start = null;
        const onMove = (e) => {
            if (!start) return;
            this._applyWindow({
                left: start.win.left,
                top: start.win.top,
                width: start.win.width + (e.clientX - start.x),
                height: start.win.height + (e.clientY - start.y),
            });
            e.preventDefault();
        };
        const onUp = () => {
            if (!start) return;
            start = null;
            this.shell.classList.remove('dragging');
            this._saveWindow(this._currentWindow());
            window.removeEventListener('pointermove', onMove);
            window.removeEventListener('pointerup', onUp);
        };
        this.resizeHandle.addEventListener('pointerdown', (e) => {
            if (window.innerWidth <= 768) return;
            start = { x: e.clientX, y: e.clientY, win: this._currentWindow() };
            this.shell.classList.add('dragging');
            window.addEventListener('pointermove', onMove);
            window.addEventListener('pointerup', onUp);
            e.preventDefault();
        });
    }
    setMessages(msgs, unread) {
        this.messages = msgs || [];
        this.render();
        this.setUnread(unread || 0);
    }
    setMood(face) {
        if (!face || face === this.moodFace) return;
        this.moodFace = face;
        if (this.isOpen) this.render();
    }
    push(role, text, markUnread, speaker) {
        this.messages.push({ role, content: text, speaker: speaker || '' });
        if (role === 'assistant') this.hideTyping();
        this.render();
        if (role === 'assistant') {
            // 面板开着就当她已经在看：不点红点，直接标已读
            if (this.isOpen) this._markReadThrottled();
            else if (markUnread) this.setUnread(this.unread + 1);
        }
    }
    pushSticker(url) {
        this.messages.push({ role: 'user', sticker: url });
        this.render();
    }
    showTyping() {
        if (!this.list || document.getElementById('phoneTyping')) return;
        const el = document.createElement('div');
        el.id = 'phoneTyping';
        el.className = 'phone-msg her phone-typing';
        el.innerHTML = '<span></span><span></span><span></span>';
        this.list.appendChild(el);
        this.list.scrollTop = this.list.scrollHeight;
    }
    hideTyping() {
        const el = document.getElementById('phoneTyping');
        if (el) el.remove();
    }
    setUnread(n) {
        // 面板开着的时候不存在"未读"：从轮询回来的旧计数一律按 0 处理
        if (this.isOpen && n > 0) {
            this._markReadThrottled();
            n = 0;
        }
        this.unread = n;
        if (!this.badge) return;
        this.badge.textContent = n > 99 ? '99+' : String(n);
        this.badge.style.display = n > 0 ? 'flex' : 'none';
    }
    render() {
        if (!this.list) return;
        // 她的头像：一个会随心情变化的颜文字（固定宽度的格子，气泡才排得齐）
        const face = this.moodFace
            || (window.emotionAssistant && window.emotionAssistant.chatManager
                && window.emotionAssistant.chatManager.moodFace)
            || '(ᗜ ‸ ᗜ)';
        let prevWasHer = false;
        this.list.innerHTML = this.messages.length === 0
            ? '<div class="phone-empty">还没有消息</div>'
            : this.messages.map(m => {
                const sticker = m.sticker || (m.role === 'user' ? (stickerMessageOf(m.content) || {}).url : null);
                const inner = sticker
                    ? `<img class="phone-sticker" src="${this._e(sticker)}" alt="表情包">`
                    : this._e(m.role === 'user' ? unwrapStructured(m.content)
                                                   : protectKaomoji(stripSpeakerPrefix(unwrapStructured(m.content))));
                if (m.role === 'user') {
                    prevWasHer = false;
                    return `<div class="phone-row me"><div class="phone-msg me">${inner}</div></div>`;
                }
                // 手机里第三个人（妈妈、室友）发来的消息：带上名字，换个颜色
                if (m.speaker) {
                    prevWasHer = false;
                    return `<div class="phone-row npc"><div class="phone-msg npc">`
                         + `<span class="phone-npc-name">${this._e(m.speaker)}</span>${inner}</div></div>`;
                }
                const grouped = prevWasHer;
                prevWasHer = true;
                return `<div class="phone-row her">`
                     + `<span class="phone-avatar${grouped ? ' phone-avatar-ghost' : ''}">`
                     + (grouped ? '' : this._e(face)) + `</span>`
                     + `<div class="phone-msg her">${inner}</div></div>`;
            }).join('');
        this.list.scrollTop = this.list.scrollHeight;
    }
    async send() {
        const text = (this.input.value || '').trim();
        if (!text) return;
        this.input.value = '';
        const cm = window.emotionAssistant && window.emotionAssistant.chatManager;
        if (!cm) return;
        cm.inputEl.value = text;
        await cm.sendMessage('phone');
    }
    openPhone() {
        if (!this.overlay) return;
        this._applyWindow(this._clamp(this._win || this._currentWindow()));
        this.overlay.classList.add('show');
        this.isOpen = true;
        this.setUnread(0);
        this._markRead();
        if (this.input) this.input.focus();
    }
    close() {
        if (!this.overlay) return;
        this.overlay.classList.remove('show');
        this.isOpen = false;
    }
    toggle() { this.isOpen ? this.close() : this.openPhone(); }
    async _markRead() {
        const cm = window.emotionAssistant && window.emotionAssistant.chatManager;
        if (!cm || !cm.currentConvId) return;
        try { await authFetch(`/api/phone/read/${cm.currentConvId}`, { method: 'POST' }); } catch (e) {}
    }
    // 面板开着时新消息会接连到达，防抖一下再告诉服务端，别每条都打一次
    _markReadThrottled() {
        if (this._readTimer) return;
        this._readTimer = setTimeout(() => {
            this._readTimer = null;
            this._markRead();
        }, 800);
    }
    _e(s) { const d = document.createElement('div'); d.textContent = s == null ? '' : s; return d.innerHTML; }
}

/** 近况面板：她记着的事（生活记忆）+ 真实发生过的近况。
 *  不再有生成器自白、自动展开、里程碑星标和「N 个事件」这种游戏化措辞。 */
class EventPanel {
    constructor() {
        this.panel = document.getElementById('eventPanel');
        this.storyTimeEl = document.querySelector('#eventStoryTime .time-text');
        this.lifeNotesEl = document.getElementById('lifeNotes');
        this.eventList = document.getElementById('eventList');
        this.btnClose = document.getElementById('btnEventClose');
        this._hasLifeNotes = false;
        if (this.btnClose) this.btnClose.addEventListener('click', () => this.close());
    }
    init(cfg) {
        this.cfg = cfg || {};
        // 不再用「第一天」当占位：真实日期由 scene/history 的 wall_time 填
        this.updateStoryTime('');
        this.showEmpty();
    }
    updateStoryTime(t) { if (this.storyTimeEl && t) this.storyTimeEl.textContent = t; }
    // 兼容旧调用：故事摘要不再单独展示
    updateSummary() {}
    showEmpty() {
        if (!this.eventList) return;
        const text = this._hasLifeNotes ? '最近没发生什么特别的事。' : '日子还长，慢慢来。';
        this.eventList.innerHTML = `<div class="event-empty">${text}</div>`;
    }
    /** 近况数据可能来自 /api/history、/api/events 或 SSE */
    applyData(data) {
        if (!data) return;
        if (data.wall_time || data.story_time) {
            this.updateStoryTime(data.wall_time || data.story_time);
        }
        if (Object.prototype.hasOwnProperty.call(data, 'life_notes')) {
            this.renderLifeNotes(data.life_notes);
        }
        if (Array.isArray(data.events)) {
            if (data.events.length > 0) this.renderEvents(data.events);
            else this.showEmpty();
        }
    }
    async refresh(convId) {
        if (!convId) return;
        try {
            const res = await authFetch(`/api/events/${convId}`);
            if (!res.ok) return;
            this.applyData(await res.json());
        } catch (e) {}
    }
    renderLifeNotes(notes) {
        if (!this.lifeNotesEl) return;
        const facts = (notes && Array.isArray(notes.facts) ? notes.facts : []).filter(Boolean);
        const selfNotes = (notes && Array.isArray(notes.self) ? notes.self : []).filter(Boolean);
        const days = (notes && Array.isArray(notes.days) ? notes.days : []).filter(Boolean);
        const tensions = (notes && Array.isArray(notes.tensions) ? notes.tensions : []).filter(Boolean);
        const threads = (notes && Array.isArray(notes.threads) ? notes.threads : [])
            .filter(t => t && t.text && t.status !== 'done' && t.status !== 'completed')
            .map(t => t.text);
        const moments = (notes && Array.isArray(notes.moments) ? notes.moments : []).filter(Boolean);
        const hasAny = facts.length > 0 || selfNotes.length > 0 || days.length > 0
            || tensions.length > 0 || threads.length > 0 || moments.length > 0;
        this._hasLifeNotes = hasAny;
        if (!hasAny) {
            this.lifeNotesEl.style.display = 'none';
            this.lifeNotesEl.innerHTML = '';
            return;
        }
        const group = (label, items) => items.length
            ? `<div class="life-note-group"><div class="life-note-label">${label}</div>` +
              `<ul class="life-note-list">${items.map(t => `<li>${this._e(t)}</li>`).join('')}</ul></div>`
            : '';
        this.lifeNotesEl.innerHTML = '<div class="life-notes-title">她记着的事</div>' +
            group('心里还搁着的事', tensions) +
            group('她自己的事', selfNotes) +
            group('最近的日子', days) +
            group('说好的，还没做完', threads) +
            group('她记得的你', facts) +
            group('最近的小事', moments);
        this.lifeNotesEl.style.display = 'block';
        this.lifeNotesEl.scrollTop = 0;
    }
    renderEvents(events) {
        if (!this.eventList) return;
        if (!Array.isArray(events) || events.length === 0) { this.showEmpty(); return; }
        const groups = this._groupByDay(events);
        const dayKeys = Object.keys(groups);
        if (dayKeys.length === 0) { this.showEmpty(); return; }
        const latestDay = dayKeys[dayKeys.length - 1];
        let html = '';
        dayKeys.forEach((day) => {
            const dayEvents = groups[day];
            const count = dayEvents.length;
            const isExpanded = day === latestDay || dayKeys.length <= 2;
            html += `<div class="day-group${isExpanded ? ' expanded' : ''}" data-day="${this._e(day)}">`;
            html += `<div class="day-group-header" onclick="this.parentElement.classList.toggle('expanded')">`;
            html += `<span class="day-arrow"></span>`;
            html += `<span class="day-label">${this._e(day)}</span>`;
            html += `<span class="day-count">${count} 条</span>`;
            html += `</div><div class="day-group-body">`;
            dayEvents.forEach((ev, i) => {
                if (ev.event_type === 'time_advance') {
                    const t = ev.story_time ? this._extractTime(ev.story_time) : '';
                    html += `<div class="event-time-divider"><span class="time-label">${this._e(t || ev.title)}</span></div>`;
                    return;
                }
                const iconSvg = SVG_ICONS[ev.event_type] || SVG_ICONS.misc;
                const typeClass = ` event-${ev.event_type}`;
                const timeLabel = ev.story_time ? this._extractTime(ev.story_time) : '';
                html += `<div class="event-card${typeClass}" style="animation-delay: ${i * 0.03}s">`;
                html += `<div class="event-card-header"><span class="event-type-icon">${iconSvg}</span>`;
                html += `<span class="event-card-title">${this._e(ev.title)}</span></div>`;
                html += `<div class="event-card-desc">${this._e(ev.description)}</div>`;
                if (timeLabel) html += `<div class="event-card-time">${timeLabel}</div>`;
                html += `</div>`;
            });
            html += `</div></div>`;
        });
        if (events.length > 30) {
            html += `<button class="event-expand-btn" onclick="document.querySelectorAll('.day-group').forEach(g=>g.classList.add('expanded'));this.style.display='none'">展开更早的近况</button>`;
        }
        this.eventList.innerHTML = html;
        this.eventList.scrollTop = this.eventList.scrollHeight;
    }
    _groupByDay(events) {
        const groups = {};
        const dayRe = /(第[^\s]+天)/;
        events.forEach(ev => {
            const m = ev.story_time ? ev.story_time.match(dayRe) : null;
            // 服务端给了真实日期标签就按「12月15日 周二」分组；老数据退回「第N天」
            const day = ev.day_label || (m ? m[1] : '早些时候');
            if (!groups[day]) groups[day] = [];
            groups[day].push(ev);
        });
        return groups;
    }
    _extractTime(storyTime) {
        const m = storyTime.match(/[早上下晚凌][晨午晚]?\s*\d{1,2}:\d{2}/);
        if (m) return m[0];
        const m2 = storyTime.match(/\d{1,2}:\d{2}/);
        return m2 ? m2[0] : storyTime;
    }
    clear() {
        this._hasLifeNotes = false;
        this.renderLifeNotes(null);
        this.showEmpty();
    }
    toggle() { if (window.innerWidth <= 768) this.panel.classList.toggle('open'); else this.panel.classList.toggle('collapsed'); }
    open() { this.panel.classList.remove('collapsed'); this.panel.classList.add('open'); }
    close() { if (window.innerWidth <= 768) this.panel.classList.remove('open'); else this.panel.classList.add('collapsed'); }
    _e(s) { const d = document.createElement('div'); d.textContent = s == null ? '' : s; return d.innerHTML; }
}

class HistoryManager {
    constructor(chatManager) {
        this.chatManager = chatManager;
        this.listEl = document.getElementById('historyList');
        this.btnNewChat = document.getElementById('btnNewChat');
        this.btnMergeOld = document.getElementById('btnMergeOld');
        this.btnBulkMode = document.getElementById('btnBulkMode');
        this.bulkBar = document.getElementById('bulkBar');
        this.bulkAll = document.getElementById('bulkAll');
        this.bulkCount = document.getElementById('bulkCount');
        this.btnBulkDelete = document.getElementById('btnBulkDelete');
        this.btnBulkCancel = document.getElementById('btnBulkCancel');
        this.conversations = [];
        this.selectMode = false;
        this.selected = new Set();
        this._bindEvents();
    }
    _bindEvents() {
        this.btnNewChat.addEventListener('click', () => {
            this._exitSelect();
            this.chatManager.newConversation();
            this.loadHistory();
        });
        this.listEl.addEventListener('click', (e) => {
            const item = e.target.closest('.history-item');
            if (!item) return;
            const convId = item.dataset.id;
            if (this.selectMode) {
                e.preventDefault();
                this._toggleOne(convId);
                return;
            }
            if (e.target.closest('.btn-delete')) {
                e.stopPropagation();
                this.deleteConversation(convId);
                return;
            }
            this._setActive(convId);
            this.chatManager.loadConversation(convId);
        });
        if (this.btnMergeOld) this.btnMergeOld.addEventListener('click', () => this.mergeOldConversations());
        if (this.btnBulkMode) this.btnBulkMode.addEventListener('click', () => this._toggleSelectMode());
        if (this.bulkAll) this.bulkAll.addEventListener('change', () => this._toggleAll(this.bulkAll.checked));
        if (this.btnBulkDelete) this.btnBulkDelete.addEventListener('click', () => this.deleteSelected());
        if (this.btnBulkCancel) this.btnBulkCancel.addEventListener('click', () => this._exitSelect());
    }
    async loadHistory() {
        try {
            const res = await authFetch('/api/history');
            this.conversations = await res.json();
            this._render(this.conversations);
            return this.conversations;
        } catch (e) { this.listEl.innerHTML = ''; return []; }
    }
    /** v9.0：把其它旧会话合并进当前这段生活，真正只剩一条时间线 */
    async mergeOldConversations() {
        await this.loadHistory();
        const target = this.chatManager.currentConvId || (this.conversations[0] && this.conversations[0].id);
        if (!target) { alert('还没有可以合并的生活。'); return; }
        const sources = this.conversations.filter(c => c.id !== target).map(c => c.id);
        if (!sources.length) { alert('只有这一段生活，没有需要合并的旧会话。'); return; }
        const targetTitle = this.conversations.find(c => c.id === target);
        const name = targetTitle && targetTitle.title && targetTitle.title !== '新对话'
            ? `「${targetTitle.title}」` : '当前这段生活';
        const ok = confirm(
            `把另外 ${sources.length} 段旧会话合并进${name}？\n\n` +
            '旧会话会删除；消息、近况、地点、东西、人和她记着的事都会并到同一条时间线上。\n' +
            '合并后旧消息会按原来的真实时间排在前面，当前生活接着往后走。'
        );
        if (!ok) return;
        this.btnMergeOld.disabled = true;
        try {
            const res = await authFetch('/api/history/merge', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ target_id: target, source_ids: sources, delete_sources: true }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.error || '合并失败');
            await this.loadHistory();
            await this.chatManager.loadConversation(target);
            alert(`已合并 ${data.merged_sources ? data.merged_sources.length : sources.length} 段旧会话：` +
                  `消息 ${data.messages} 条、近况 ${data.events} 条、记忆 ${data.life_notes} 条。`);
        } catch (e) {
            alert(e.message || '合并失败');
        } finally {
            this.btnMergeOld.disabled = false;
        }
    }
    _render(conversations) {
        if (!conversations || conversations.length === 0) {
            this.listEl.innerHTML = '';
            this._updateBulkUI();
            return;
        }
        // 选中的会话可能已经被删掉：只保留还存在的
        const alive = new Set(conversations.map((c) => c.id));
        this.selected = new Set([...this.selected].filter((id) => alive.has(id)));
        this.listEl.innerHTML = conversations.map((c, i) => {
            const picked = this.selected.has(c.id);
            const title = c.title === '新对话' ? '新会话' : c.title;
            return `<li class="history-item ${c.id === this.chatManager.currentConvId ? 'active' : ''}` +
                   `${picked ? ' selected' : ''}${this.selectMode ? ' selecting' : ''}" ` +
                   `data-id="${c.id}" style="animation-delay: ${i * 0.04}s">` +
                   (this.selectMode ? `<span class="conv-check">${picked ? '✓' : ''}</span>` : '') +
                   `<span class="conv-title">${this._e(title)}</span>` +
                   `<span class="conv-date">${this._fd(c.updated_at)}</span>` +
                   (this.selectMode ? '' :
                       `<button class="btn-delete" title="删除"><svg viewBox="0 0 24 24" width="14" height="14" ` +
                       `fill="none" stroke="currentColor" stroke-width="2"><polyline points="3 6 5 6 21 6"/>` +
                       `<path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/>` +
                       `</svg></button>`) +
                   `</li>`;
        }).join('');
        this._updateBulkUI();
    }
    _toggleSelectMode() {
        this.selectMode ? this._exitSelect() : this._enterSelect();
    }
    _enterSelect() {
        this.selectMode = true;
        this.selected.clear();
        if (this.bulkBar) this.bulkBar.style.display = 'flex';
        if (this.btnBulkMode) this.btnBulkMode.classList.add('active');
        this._render(this.conversations);
    }
    _exitSelect() {
        if (!this.selectMode) return;
        this.selectMode = false;
        this.selected.clear();
        if (this.bulkBar) this.bulkBar.style.display = 'none';
        if (this.btnBulkMode) this.btnBulkMode.classList.remove('active');
        this._render(this.conversations);
    }
    _toggleOne(convId) {
        if (this.selected.has(convId)) this.selected.delete(convId);
        else this.selected.add(convId);
        // 只改这一行的样式，不整表重画（重画会让连点多行时的引用失效，也闪一下）
        this._syncSelection();
        this._updateBulkUI();
    }
    _toggleAll(on) {
        this.selected = on ? new Set(this.conversations.map((c) => c.id)) : new Set();
        this._syncSelection();
        this._updateBulkUI();
    }
    _syncSelection() {
        this.listEl.querySelectorAll('.history-item').forEach((item) => {
            const picked = this.selected.has(item.dataset.id);
            item.classList.toggle('selected', picked);
            const check = item.querySelector('.conv-check');
            if (check) check.textContent = picked ? '✓' : '';
        });
    }
    _updateBulkUI() {
        const n = this.selected.size;
        if (this.bulkCount) this.bulkCount.textContent = `已选 ${n} 项`;
        if (this.btnBulkDelete) this.btnBulkDelete.disabled = n === 0;
        if (this.bulkAll) {
            this.bulkAll.checked = n > 0 && n === this.conversations.length;
            this.bulkAll.indeterminate = n > 0 && n < this.conversations.length;
        }
    }
    async deleteSelected() {
        const ids = [...this.selected];
        if (!ids.length) return;
        if (!confirm(`删除选中的 ${ids.length} 个对话？删除后无法恢复。`)) return;
        this._updateBulkUI();
        if (this.btnBulkDelete) this.btnBulkDelete.disabled = true;
        try {
            const res = await authFetch('/api/history/delete', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ ids }),
            });
            const data = await res.json().catch(() => ({}));
            if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
            // 删掉的是当前正在聊的那个 → 开一个新对话
            if (ids.includes(this.chatManager.currentConvId)) this.chatManager.newConversation();
            this.selected.clear();
            await this.loadHistory();
        } catch (e) {
            alert('批量删除失败：' + (e.message || e));
        }
        this._updateBulkUI();
    }
    async deleteConversation(convId) {
        if (!confirm('删除这个对话？删除后无法恢复。')) return;
        try {
            await authFetch(`/api/history/${convId}`, { method: 'DELETE' });
            if (convId === this.chatManager.currentConvId) this.chatManager.newConversation();
            this.loadHistory();
        } catch (e) { alert('删除失败'); }
    }
    _setActive(convId) { this.listEl.querySelectorAll('.history-item').forEach((item) => item.classList.toggle('active', item.dataset.id === convId)); }
    _fd(dateStr) { if (!dateStr) return ''; const d = new Date(dateStr), now = new Date(), diff = now - d; if (diff < 60000) return 'now'; if (diff < 3600000) return Math.floor(diff / 60000) + 'm'; if (diff < 86400000) return Math.floor(diff / 3600000) + 'h'; return `${d.getMonth() + 1}/${d.getDate()}`; }
    _e(s) { const d = document.createElement('div'); d.textContent = s; return d.innerHTML; }
}

class UIController {
    constructor() {
        this.historyPanel = document.getElementById('historyPanel');
        this.overlay = document.getElementById('overlay');
        this.btnToggleSidebar = document.getElementById('btnToggleSidebar');
        this.btnRestoreSidebar = document.getElementById('btnRestoreSidebar');
        this.currentPanel = null;
        this._bindEvents();
        this._restoreSidebarState();
    }

    // 桌面端左侧栏收起 / 展开（状态记忆在 localStorage）
    _restoreSidebarState() {
        let saved = '0';
        try { saved = localStorage.getItem('yuxia_sidebar_collapsed') || '0'; } catch (e) {}
        this.setSidebarCollapsed(saved === '1', false);
    }
    setSidebarCollapsed(collapsed, persist = true) {
        if (this.historyPanel) this.historyPanel.classList.toggle('collapsed', collapsed);
        if (this.btnRestoreSidebar) this.btnRestoreSidebar.classList.toggle('show', collapsed);
        if (persist) {
            try { localStorage.setItem('yuxia_sidebar_collapsed', collapsed ? '1' : '0'); } catch (e) {}
        }
    }
    toggleSidebar() {
        const collapsed = this.historyPanel && this.historyPanel.classList.contains('collapsed');
        this.setSidebarCollapsed(!collapsed);
    }

    _bindEvents() { document.querySelectorAll('.nav-btn').forEach((btn) => btn.addEventListener('click', () => this.togglePanel(btn.dataset.panel))); this.overlay.addEventListener('click', () => this.closeAllPanels()); window.addEventListener('resize', () => { if (window.innerWidth > 768) this.closeAllPanels(); }); if (this.btnToggleSidebar) this.btnToggleSidebar.addEventListener('click', () => this.toggleSidebar()); if (this.btnRestoreSidebar) this.btnRestoreSidebar.addEventListener('click', () => this.setSidebarCollapsed(false)); const charTitle = document.getElementById('charTitle'); if (charTitle) { charTitle.style.pointerEvents = 'auto'; charTitle.style.cursor = 'pointer'; charTitle.title = '点击展开或收起近况'; charTitle.addEventListener('click', (e) => { if (e.target.closest('#locationTag') || e.target.closest('#locationPicker')) return; if (window.emotionAssistant && window.emotionAssistant.eventPanel) window.emotionAssistant.eventPanel.toggle(); }); } const btnLogout = document.getElementById('btnLogout'); if (btnLogout) btnLogout.addEventListener('click', async () => { await authFetch('/api/auth/logout', { method: 'POST' }); location.reload(); }); }
    togglePanel(panelName) { if (panelName === 'events') { if (window.emotionAssistant && window.emotionAssistant.eventPanel) window.emotionAssistant.eventPanel.toggle(); return; } if (panelName !== 'history') return; if (this.currentPanel === 'history') { this.closeAllPanels(); return; } this.closeAllPanels(); this.historyPanel.classList.add('open'); this.overlay.classList.add('show'); this.currentPanel = 'history'; }
    closeAllPanels() { this.historyPanel.classList.remove('open'); this.overlay.classList.remove('show'); this.currentPanel = null; }
}

/** API Key 设置面板：用户可覆盖服务器 config.py 中的 Key（仅本机 localStorage） */
class SettingsPanel {
    constructor() {
        this.overlay = document.getElementById('settingsOverlay');
        this.input = document.getElementById('apiKeyInput');
        this.hint = document.getElementById('apiKeyHint');
        this.hasServerKey = true;
        this._bindEvents();
    }
    _bindEvents() {
        const btnOpen = document.getElementById('btnSettings');
        if (btnOpen) btnOpen.addEventListener('click', () => this.open());
        const btnSave = document.getElementById('btnApiKeySave');
        if (btnSave) btnSave.addEventListener('click', () => this.save());
        const btnClear = document.getElementById('btnApiKeyClear');
        if (btnClear) btnClear.addEventListener('click', () => this.clear());
        const btnClose = document.getElementById('btnSettingsClose');
        if (btnClose) btnClose.addEventListener('click', () => this.close());
        const btnRestart = document.getElementById('btnRestartLife');
        if (btnRestart) btnRestart.addEventListener('click', () => this.restartLife());
        if (this.overlay) this.overlay.addEventListener('click', (e) => { if (e.target === this.overlay) this.close(); });
        if (this.input) {
            this.input.addEventListener('keydown', (e) => {
                if (e.key === 'Enter') this.save();
                else if (e.key === 'Escape') this.close();
            });
        }
    }
    setServerKeyState(hasKey) {
        this.hasServerKey = !!hasKey;
        if (this.overlay && !this.overlay.classList.contains('hidden')) this._renderHint();
    }
    open() {
        this.input.value = (window.apiKeyManager && window.apiKeyManager.get()) || '';
        this._renderHint();
        // 导出当前会话：整段对话 + 近况 + 出场的人/物件，纯文本方便排查
        const link = document.getElementById('btnExportChat');
        if (link) {
            const cm = window.emotionAssistant && window.emotionAssistant.chatManager;
            const conv = cm && cm.currentConvId;
            if (conv) {
                link.href = `/api/export/${conv}`;
                link.style.opacity = '1';
                link.style.pointerEvents = 'auto';
                link.textContent = '导出为文本';
            } else {
                link.removeAttribute('href');
                link.style.opacity = '0.5';
                link.style.pointerEvents = 'none';
                link.textContent = '先开始一段对话';
            }
        }
        this.overlay.classList.remove('hidden');
        this.input.focus();
    }
    close() { this.overlay.classList.add('hidden'); }
    save() {
        const value = this.input.value.trim();
        if (window.apiKeyManager) window.apiKeyManager.set(value);
        this._renderHint(value ? '已保存到本机浏览器，仅本设备生效' : '');
        if (value) setTimeout(() => this.close(), 700);
    }
    clear() {
        this.input.value = '';
        if (window.apiKeyManager) window.apiKeyManager.clear();
        this._renderHint('已清除，将使用服务器配置的 Key');
    }
    /** 重新开始生活：另开一段不继承任何记忆的新生活；旧会话仍保留在历史里 */
    async restartLife() {
        const ok = confirm(
            '重新开始生活？\n\n' +
            '会另起一段新生活：家、人和记忆都会重新开始，她不会再记得现在这段日子。\n' +
            '现在这段会话仍保留在历史里，随时可以回去看。'
        );
        if (!ok) return;
        const btn = document.getElementById('btnRestartLife');
        if (btn) { btn.disabled = true; btn.textContent = '正在开始…'; }
        try {
            const res = await authFetch('/api/history/new', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ fresh: true }),
            });
            const data = await res.json().catch(() => ({}));
            if (!res.ok || !data.id) throw new Error(data.error || `HTTP ${res.status}`);
            const app = window.emotionAssistant;
            this.close();
            if (app && app.chatManager) {
                await app.chatManager.loadConversation(data.id);
                if (app.historyManager) app.historyManager.loadHistory();
            }
        } catch (e) {
            alert('重新开始失败：' + (e.message || e));
        } finally {
            if (btn) { btn.disabled = false; btn.textContent = '重新开始生活'; }
        }
    }
    _renderHint(msg) {
        const isSet = !!(window.apiKeyManager && window.apiKeyManager.isSet());
        let text = msg;
        if (!text) {
            if (isSet) text = '当前使用你填写的 Key';
            else if (this.hasServerKey) text = '留空则使用服务器 config.py 中配置的 Key';
            else text = '服务器未配置 Key，请填写你自己的 DeepSeek Key';
        }
        this.hint.textContent = text;
        this.hint.className = 'settings-hint' + (isSet ? ' ok' : (this.hasServerKey ? '' : ' warn'));
    }
}

class StickerPanel {
    constructor() {
        this.el = document.getElementById('stickerPanel');
        this.grid = document.getElementById('stickerGrid');
        this.file = document.getElementById('stickerFile');
        this.hint = document.getElementById('stickerHint');
        this.filters = document.getElementById('stickerFilters');
        this.items = [];
        this.emotions = [];
        this.emotion = '';      // 当前筛的情绪桶，空 = 全部
        this.isOpen = false;
        this._bind();
    }
    _bind() {
        const close = document.getElementById('btnStickerClose');
        if (close) close.addEventListener('click', () => this.close());
        const refresh = document.getElementById('btnStickerRefresh');
        // 刷新 = 重新扫描目录 + 给新图打标，然后重载列表
        // （往 static/stickers/ 里丢文件之后，点这一下就够了）
        if (refresh) refresh.addEventListener('click', () => this.reindex());
        const imp = document.getElementById('btnStickerImport');
        if (imp) imp.addEventListener('click', () => this.file && this.file.click());
        if (this.file) this.file.addEventListener('change', () => this._upload());
        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape' && this.isOpen) this.close();
        });
    }
    toggle() { this.isOpen ? this.close() : this.open(); }
    open() {
        if (!this.el) return;
        this.isOpen = true;
        this.el.classList.add('open');
        this.load();
    }
    close() {
        this.isOpen = false;
        if (this.el) this.el.classList.remove('open');
    }
    _channel() {
        const radio = document.querySelector('input[name="stickerChannel"]:checked');
        const cm = window.emotionAssistant && window.emotionAssistant.chatManager;
        if (cm && !cm.coLocated) return 'phone';    // 异地只能发手机
        return radio ? radio.value : 'chat';
    }
    async reindex() {
        if (this.hint) this.hint.textContent = '正在扫描并打标…';
        try {
            const res = await authFetch('/api/stickers/refresh', { method: 'POST' });
            const data = await res.json().catch(() => ({}));
            if (this.hint) {
                this.hint.textContent = `重扫完成：共 ${data.total || 0} 张` +
                    (data.indexed ? `，新增 ${data.indexed}` : '') +
                    (data.tagged_now ? `，打标 ${data.tagged_now}` : '');
            }
        } catch (e) {
            if (this.hint) this.hint.textContent = '重扫失败：' + (e.message || e);
        }
        await this.load();
    }
    async load() {
        if (!this.grid) return;
        try {
            const q = this.emotion ? '&emotion=' + encodeURIComponent(this.emotion) : '';
            const res = await authFetch('/api/stickers/list?limit=300' + q);
            if (!res.ok) return;
            const data = await res.json();
            this.items = data.items || [];
            this.emotions = data.emotions || [];
            this.renderFilters();
            this.render();
            if (this.hint) {
                this.hint.textContent = this.items.length
                    ? `共 ${data.total || this.items.length} 张，点图直接发送`
                    : '表情包库是空的';
            }
        } catch (e) { /* 忽略 */ }
    }
    // 情绪桶按钮：后端把 171 个自由情绪词归成了十来个桶，这一排才排得下
    renderFilters() {
        if (!this.filters) return;
        if (!this.emotions.length) {
            this.filters.innerHTML = '';
            return;
        }
        const chip = (label, active, value) =>
            `<button class="sticker-chip${active ? ' active' : ''}" data-e="${this._e(value)}">${this._e(label)}</button>`;
        this.filters.innerHTML = chip('全部', !this.emotion, '') +
            this.emotions.map(e => chip(e, this.emotion === e, e)).join('');
        this.filters.querySelectorAll('.sticker-chip').forEach(btn => {
            btn.addEventListener('click', () => {
                this.emotion = btn.dataset.e || '';
                this.load();
            });
        });
    }
    render() {
        if (!this.grid) return;
        if (!this.items.length) {
            this.grid.innerHTML = '<div class="sticker-empty">表情包库是空的，点「相册导入」一次选多张图</div>';
            return;
        }
        this.grid.innerHTML = this.items.map((it, i) => {
            const tip = [it.emotion, it.caption].filter(Boolean).join(' / ');
            return `<img class="sticker-pick" data-i="${i}" src="${this._e(it.url)}" ` +
                   `title="${this._e(tip)}" alt="${this._e(it.emotion || '表情')}">`;
        }).join('');
        this.grid.querySelectorAll('.sticker-pick').forEach(img => {
            img.addEventListener('click', () => {
                const item = this.items[Number(img.dataset.i)];
                if (item) this._send(item);
            });
        });
    }
    _send(item) {
        const cm = window.emotionAssistant && window.emotionAssistant.chatManager;
        if (!cm) return;
        const channel = this._channel();
        this.close();
        cm.sendMessage(channel === 'phone' ? 'phone' : undefined, item);
    }
    async _upload() {
        const files = Array.from((this.file && this.file.files) || []);
        if (!files.length) return;
        if (this.hint) this.hint.textContent = `正在导入 ${files.length} 张…`;
        const form = new FormData();
        files.forEach(f => form.append('files', f, f.name));
        try {
            const res = await authFetch('/api/stickers/upload', { method: 'POST', body: form });
            const data = await res.json().catch(() => ({}));
            if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
            if (this.hint) {
                this.hint.textContent = `导入 ${data.uploaded_count || 0} 张` +
                    (data.duplicates ? `，重复 ${data.duplicates}` : '') +
                    (data.pending ? `，还有 ${data.pending} 张待打标` : '');
            }
            await this.load();
        } catch (e) {
            if (this.hint) this.hint.textContent = '导入失败：' + (e.message || e);
        } finally {
            if (this.file) this.file.value = '';
        }
    }
    _e(t) {
        const d = document.createElement('div');
        d.textContent = t == null ? '' : String(t);
        return d.innerHTML;
    }
}

class EmotionAssistant {
    constructor() {
        this.chatManager = new ChatManager();
        this.historyManager = new HistoryManager(this.chatManager);
        this.eventPanel = new EventPanel();
        this.phonePanel = new PhonePanel();
        window.phonePanel = this.phonePanel;
        this.stickerPanel = new StickerPanel();
        window.stickerPanel = this.stickerPanel;
        this.settingsPanel = new SettingsPanel();
        this.uiController = new UIController();
        window.emotionAssistant = this;
        this._idleTimer = null;
        this._init();
    }
    async _init() {
        await this._loadClientConfig();
        const convs = await this.historyManager.loadHistory();
        await this._restoreLastConversation(convs);
        document.getElementById('messageInput').focus();
        this._startIdlePolling();
        this._startClockTicking();
    }

    /** 刷新页面后回到上次那段日子：历史列表里还在就打开它，否则保持原来的空状态 */
    async _restoreLastConversation(convs) {
        let saved = '';
        try { saved = localStorage.getItem('yuxia_current_conv') || ''; } catch (e) {}
        if (!saved) return;
        const list = Array.isArray(convs) ? convs : [];
        if (!list.some(c => c && c.id === saved)) {
            try { localStorage.removeItem('yuxia_current_conv'); } catch (e) {}
            return;
        }
        if (this.historyManager) this.historyManager._setActive(saved);
        await this.chatManager.loadConversation(saved);
    }

    /** 故事时间跟着真实时间走：界面上的钟每 15 秒自己往前一格，
     *  不再只在进页面或发消息时才动一下。 */
    _startClockTicking() {
        if (this._clockTimer) return;
        this._clockTimer = setInterval(() => {
            const cm = this.chatManager;
            if (!cm || !cm.storyMinutes) return;
            const at = cm._clockAt || Date.now();
            const extra = Math.floor((Date.now() - at) / 60000);
            if (extra <= 0) return;
            const text = cm.lifeStartDate
                ? formatWallClock(cm.storyMinutes + extra, cm.lifeStartDate)
                : formatStoryMinutes(cm.storyMinutes + extra);
            if (this.eventPanel) this.eventPanel.updateStoryTime(text);
            cm._updateHeadClock(text);
        }, 15000);
    }
    _startIdlePolling() {
        if (this._idleTimer) { clearInterval(this._idleTimer); this._idleTimer = null; }
        // 暂停时完全不轮询：既省额度，也不会突然冒出她的行动
        const cm = this.chatManager;
        if (cm && cm.paused) return;
        // 每 N 秒问一次：她是否要自己接着做点什么（是否行动由服务端/模型判断）
        const seconds = this.idlePollSeconds || 20;
        this._idleTimer = setInterval(() => this._pollIdle(), seconds * 1000);
    }
    async _pollIdle() {
        const cm = this.chatManager;
        if (!cm || !cm.currentConvId || cm.isProcessing) return;
        if (cm.paused) return;
        // 页面在后台也继续问，只是放慢到三倍间隔。
        // 以前这里直接 return：切到别的标签页再回来，会发现她一动不动地站了很久。
        if (document.hidden) {
            this._hiddenTicks = (this._hiddenTicks || 0) + 1;
            if (this._hiddenTicks % 3 !== 0) return;
        } else {
            this._hiddenTicks = 0;
        }
        try {
            const res = await authFetch(`/api/idle/${cm.currentConvId}`, { method: 'POST' });
            if (!res.ok) return;
            const data = await res.json();
            if (!data.acted) {
                if (data.unread) this.phonePanel.setUnread(data.unread);
                if (data.life_start_date) cm.lifeStartDate = data.life_start_date;
                if (typeof data.story_minutes === 'number') {
                    cm.storyMinutes = data.story_minutes;
                    cm._clockAt = data.sync_at ? data.sync_at * 1000 : Date.now();
                    const label = data.wall_time
                        || formatWallClock(data.story_minutes, cm.lifeStartDate);
                    if (this.eventPanel) this.eventPanel.updateStoryTime(label);
                    cm._updateHeadClock(label);
                }
                return;
            }
            // 她按日程换了地方 + 同时说了句话：先把场景更新掉，别让位置停在旧地方
            if (data.scene) cm.applyScene(data.scene);
            if (data.action === 'move') {
                cm._addWorldNarration(data.location ? '尤夏去了' + data.location : '尤夏走开了', 'low');
                if (data.scene) cm.applyScene(data.scene);
                if (this.eventPanel) this.eventPanel.refresh(cm.currentConvId);
            } else if (data.action === 'lead') {
                cm._addWorldNarration(`尤夏拉着你去了${data.location || '别处'}`, 'low');
                if (data.scene) cm.applyScene(data.scene);
                if (this.eventPanel) this.eventPanel.refresh(cm.currentConvId);
            } else if (data.action === 'act') {
                if (data.visible && data.text) cm._addYuxiaAction(data.text);
                if (data.events && this.eventPanel) this.eventPanel.applyData({ events: data.events });
            } else if (data.channel === 'phone') {
                this.phonePanel.push('assistant', data.text, true);
            } else {
                cm._addBubble('assistant', data.text);
            }
            if (data.story_time || data.wall_time) {
                if (data.life_start_date) cm.lifeStartDate = data.life_start_date;
                if (typeof data.story_minutes === 'number') {
                    cm.storyMinutes = data.story_minutes;
                    cm._clockAt = data.sync_at ? data.sync_at * 1000 : Date.now();
                }
                const label = data.wall_time
                    || (typeof data.story_minutes === 'number'
                        ? formatWallClock(data.story_minutes, cm.lifeStartDate)
                        : data.story_time);
                if (this.eventPanel) this.eventPanel.updateStoryTime(label);
                cm._updateHeadClock(label);
            }
        } catch (e) {}
    }
    async _loadClientConfig() {
        try {
            const res = await fetch('/api/config');
            const cfg = await res.json();
            this.eventPanel.init(cfg);
            this.settingsPanel.setServerKeyState(cfg.has_server_key);
            if (cfg.idle_poll_seconds) {
                this.idlePollSeconds = cfg.idle_poll_seconds;
                this._startIdlePolling();   // 用服务端下发的间隔重启轮询
            }
        } catch (e) {
            this.eventPanel.init({ default_story_time: '' });
        }
    }
    onConvIdChange(convId) {
        // 新会话建立后：刷新历史列表，并把继承来的「她记着的事」与近况拉过来
        this.historyManager.loadHistory();
        if (convId && this.eventPanel) this.eventPanel.refresh(convId);
    }
}

let auth, appInstance = null;
function onAuthSuccess() { if (!appInstance) appInstance = new EmotionAssistant(); }
document.addEventListener('DOMContentLoaded', async () => { auth = new AuthManager(); if (await auth.init()) onAuthSuccess(); });
