/* 智能锁视频监控中心 · Vue 3 + Element Plus 前端 */
const { createApp, ref, reactive, computed, watch, nextTick, onMounted, onUnmounted } = Vue;
const { ElMessage, ElMessageBox } = ElementPlus;

/* ---------------- 基础工具 ---------------- */
const store = reactive({
  authed: true,
  initialized: true,
  system_name: '智能锁视频监控中心',
  version: '',
  unread: 0,
  notify_desktop: false,
  lastNotifyTs: 0,
  mi_logged_in: false,
  daemon: false,
  rev: 0,
  player: { open: false, rel: '', time: 0 },
});

function bump() { store.rev++; }

async function api(path, opts = {}) {
  const init = { cache: 'no-store', ...opts };
  if (init.body && typeof init.body !== 'string' && !(init.body instanceof Blob)) {
    init.body = JSON.stringify(init.body);
    init.headers = { 'Content-Type': 'application/json', ...(init.headers || {}) };
  }
  const r = await fetch(path, init);
  const ct = r.headers.get('content-type') || '';
  let data = ct.includes('application/json') ? await r.json() : await r.text();
  if (!r.ok) {
    if (r.status === 401 || r.status === 403) store.authed = false;
    throw new Error((data && data.detail) || ('请求失败 ' + r.status));
  }
  return data;
}

async function refreshBadges() {
  try {
    const n = await api('/api/notifications');
    store.unread = n.unread;
    const items = n.items || [];
    const latest = items.length ? Number(items[0].ts || 0) : 0;
    // 新通知到达时弹浏览器桌面提醒（GPU 异常尤其重要）
    if (store.lastNotifyTs && latest > store.lastNotifyTs && store.notify_desktop
        && 'Notification' in window && Notification.permission === 'granted') {
      const fresh = items.filter(x => Number(x.ts || 0) > store.lastNotifyTs);
      (fresh.length ? fresh : items.slice(0, 1)).slice(0, 3).forEach(x => {
        try { new Notification(x.title, { body: (x.message || '').slice(0, 200) }); } catch (e) {}
      });
    }
    if (latest) store.lastNotifyTs = latest;
  } catch (e) { /* ignore */ }
}

function askDesktopNotify() {
  if (!('Notification' in window)) return Promise.resolve(false);
  if (Notification.permission === 'granted') return Promise.resolve(true);
  if (Notification.permission === 'denied') return Promise.resolve(false);
  return Notification.requestPermission().then(p => p === 'granted');
}

function fmtSize(n) {
  n = Number(n || 0);
  const u = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return (i === 0 ? Math.round(n) : n.toFixed(1)) + ' ' + u[i];
}
function fmtDuration(s) {
  if (!s) return '—';
  s = Math.round(Number(s));
  const m = Math.floor(s / 60);
  return m ? `${m}:${String(s % 60).padStart(2, '0')}` : `${s}s`;
}
function fmtUptime(sec) {
  sec = Number(sec || 0);
  const d = Math.floor(sec / 86400), h = Math.floor((sec % 86400) / 3600), m = Math.floor((sec % 3600) / 60);
  if (d) return `${d} 天 ${h} 小时`;
  if (h) return `${h} 小时 ${m} 分`;
  return `${m} 分钟`;
}
function catLabel(cat) {
  return { doorbell: '门铃', motion: '人体检测', unlock: '开门', close: '关门', alarm: '异常', record: '录像' }[cat] || '录像';
}
function batClass(v) {
  if (v == null) return 'low';
  if (v >= 50) return 'ok';
  if (v >= 20) return 'mid';
  return 'low';
}
function batText(v) { return v == null ? '未知' : v + '%'; }
function fmtClock(sec) {
  if (!sec) return '';
  const d = new Date(sec * 1000);
  const p = n => String(n).padStart(2, '0');
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}
function catIcon(cat) {
  return { doorbell: 'Bell', motion: 'User', unlock: 'Unlock', close: 'Lock', alarm: 'Warning', record: 'VideoCamera' }[cat] || 'VideoCamera';
}
function openPlayer(rel, time) {
  store.player.rel = rel;
  store.player.time = time || 0;
  store.player.open = true;
}

/* ---------------- 登录 / 初始化 ---------------- */
const LoginView = {
  emits: ['done'],
  setup(props, { emit }) {
    const initialized = ref(store.initialized);
    const form = reactive({ password: '', password2: '', captcha: '' });
    const loading = ref(false);
    const needCaptcha = ref(false);
    const captchaSrc = ref('');
    const errMsg = ref('');
    const banLeft = ref(0);
    let timer = null;

    function refreshCaptcha() { captchaSrc.value = '/api/auth/captcha?t=' + Date.now(); }
    function startBan(sec) {
      banLeft.value = sec;
      clearInterval(timer);
      timer = setInterval(() => {
        banLeft.value -= 1;
        if (banLeft.value <= 0) { clearInterval(timer); banLeft.value = 0; errMsg.value = ''; }
      }, 1000);
    }
    async function submit() {
      if (loading.value || banLeft.value > 0) return;
      errMsg.value = '';
      loading.value = true;
      try {
        if (!initialized.value) {
          if (form.password !== form.password2) throw new Error('两次输入的密码不一致');
          await api('/api/auth/setup', { method: 'POST', body: { password: form.password, password2: form.password2 } });
        } else {
          const body = { password: form.password };
          if (needCaptcha.value) body.captcha = form.captcha;
          const r = await fetch('/api/auth/login', {
            method: 'POST', cache: 'no-store',
            headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
          });
          const j = await r.json().catch(() => ({}));
          if (!r.ok) {
            const d = j.detail || {};
            if (typeof d === 'string') {
              errMsg.value = d;
            } else {
              errMsg.value = d.message || '登录失败';
              if (d.need_captcha) { needCaptcha.value = true; refreshCaptcha(); form.captcha = ''; }
              if (d.banned && d.retry_after) startBan(d.retry_after);
            }
            return;
          }
        }
        store.authed = true;
        emit('done');
      } catch (e) {
        errMsg.value = e.message || '登录失败';
      } finally {
        loading.value = false;
      }
    }
    onUnmounted(() => clearInterval(timer));
    return { initialized, form, loading, needCaptcha, captchaSrc, errMsg, banLeft, submit, refreshCaptcha, store };
  },
  template: `
  <div class="auth-wrap">
    <div class="auth-card">
      <div class="brand-badge"><el-icon><Lock /></el-icon></div>
      <div class="auth-title">{{ initialized ? '欢迎回来' : '初始化访问密码' }}</div>
      <div class="auth-sub">
        {{ initialized ? '请输入访问密码进入智能锁视频监控中心' : '这是本系统的管理入口密码，与小米账号无关。请设置一个你记得住的密码。' }}
      </div>
      <el-form @submit.prevent="submit">
        <el-form-item>
          <el-input v-model="form.password" type="password" size="large" show-password
                    :placeholder="initialized ? '访问密码' : '设置密码（至少 4 位）'" @keyup.enter="submit" />
        </el-form-item>
        <el-form-item v-if="!initialized">
          <el-input v-model="form.password2" type="password" size="large" show-password
                    placeholder="再次输入密码" @keyup.enter="submit" />
        </el-form-item>
        <div v-if="initialized && needCaptcha" class="captcha-row">
          <img :src="captchaSrc" class="captcha-img" title="点击刷新验证码" alt="验证码" @click="refreshCaptcha" />
          <el-input v-model="form.captcha" size="large" maxlength="6" placeholder="请输入验证码"
                    @keyup.enter="submit" />
        </div>
        <div v-if="errMsg" class="auth-err">{{ errMsg }}</div>
        <div v-if="banLeft > 0" class="auth-ban">
          当前 IP 已封禁，请 {{ Math.ceil(banLeft / 60) }} 分钟后重试（{{ banLeft }} 秒）
        </div>
        <el-button type="primary" :loading="loading" :disabled="banLeft > 0" @click="submit">
          {{ initialized ? '进 入 系 统' : '保 存 并 进 入' }}
        </el-button>
      </el-form>
      <div class="auth-hint">连续输错 3 次需输入验证码，连续 6 次将封禁当前 IP 30 分钟。</div>
      <div class="auth-hint">小米账号登录在进入系统后的「设备管理 / 系统设置」中完成，两个登录相互独立。</div>
    </div>
  </div>`,
};

/* ---------------- 播放器 ---------------- */
const PlayerDialog = {
  setup() {
    const item = ref(null);
    const loading = ref(false);
    const videoEl = ref(null);
    const speed = ref(1);
    const speeds = [0.5, 1, 1.5, 2];
    const hint = ref('');
    const loadError = ref('');

    async function load() {
      if (!store.player.rel) return;
      loading.value = true;
      item.value = null;
      hint.value = '';
      loadError.value = '';
      try {
        const d = await api('/api/video?rel=' + encodeURIComponent(store.player.rel));
        item.value = d;
        if (d.needs_transcode) {
          hint.value = '该录像为 ' + String(d.codec || 'HEVC').toUpperCase()
            + ' 编码，正在按需转码为 H.264，首次播放可能需要几秒（新录像已在保存后自动转码）…';
        }
        await nextTick();
        const v = videoEl.value;
        if (v && store.player.time) {
          v.addEventListener('loadedmetadata', () => { try { v.currentTime = store.player.time; } catch (e) {} }, { once: true });
        }
      } catch (e) {
        ElMessage.error(e.message);
        store.player.open = false;
      } finally {
        loading.value = false;
      }
    }
    function onVideoError() {
      loadError.value = '视频无法播放：可能是 HEVC 编码、文件损坏或服务器缺少 ffmpeg。请安装 ffmpeg 后重试，或下载后用本地播放器观看。';
    }
    watch(() => store.player.open, (o) => { if (o) { speed.value = 1; load(); } });
    watch(() => store.player.rel, () => { if (store.player.open) load(); });

    function setSpeed(s) {
      speed.value = s;
      if (videoEl.value) videoEl.value.playbackRate = s;
    }
    function goto(rel) { if (rel) { store.player.rel = rel; store.player.time = 0; } }
    async function del() {
      try {
        await ElMessageBox.confirm('确定将该录像移入回收站吗？', '删除录像', { type: 'warning' });
        await api('/api/videos/delete', { method: 'POST', body: { rels: [item.value.item.rel] } });
        ElMessage.success('已移入回收站');
        store.player.open = false;
        bump();
      } catch (e) { if (e !== 'cancel') ElMessage.error(e.message || '操作失败'); }
    }
    async function share() {
      try {
        const { value } = await ElMessageBox.prompt('设置分享有效期（小时）', '生成分享链接', {
          inputValue: '24', inputPattern: /^\d+$/, inputErrorMessage: '请输入数字',
        });
        const r = await api('/api/videos/share', { method: 'POST', body: { rel: item.value.item.rel, hours: Number(value) } });
        const url = location.origin + r.url;
        try { await navigator.clipboard.writeText(url); ElMessage.success('分享链接已复制到剪贴板'); }
        catch (e) { ElMessageBox.alert(url, '分享链接'); }
      } catch (e) { if (e !== 'cancel') ElMessage.error(e.message || '操作失败'); }
    }
    async function transcodeOne() {
      try {
        await api('/api/videos/transcode', { method: 'POST', body: { rel: item.value.item.rel } });
        ElMessage.success('转码任务已开始，完成后该录像可直接播放');
        bump();
      } catch (e) { ElMessage.error(e.message || '操作失败'); }
    }
    return { store, item, loading, videoEl, speed, speeds, setSpeed, goto, del, share, transcodeOne,
             hint, loadError, onVideoError, fmtSize, fmtDuration };
  },
  template: `
  <el-dialog v-model="store.player.open" width="860px" class="player-dialog" destroy-on-close
             :title="item ? item.item.name : '录像播放'">
    <div v-loading="loading">
      <template v-if="item">
        <div class="player-wrap">
          <video ref="videoEl" controls autoplay playsinline :src="item.item.media_url" @error="onVideoError"></video>
        </div>
        <el-alert v-if="loadError" :title="loadError" type="error" :closable="false" style="margin-top:10px" />
        <el-alert v-else-if="hint" :title="hint" type="info" :closable="false" style="margin-top:10px" />
        <div class="speed-row">
          <span>播放速度</span>
          <span v-for="s in speeds" :key="s" class="sp" :class="{ on: speed === s }" @click="setSpeed(s)">{{ s }}x</span>
          <span style="margin-left:auto">
            <el-button size="small" @click="goto(item.prev)" :disabled="!item.prev"><el-icon><ArrowLeft /></el-icon>上一条</el-button>
            <el-button size="small" @click="goto(item.next)" :disabled="!item.next">下一条<el-icon><ArrowRight /></el-icon></el-button>
          </span>
        </div>
        <div class="player-meta">
          <div class="row"><span>事件类型</span><span>{{ item.item.event_label }}</span></div>
          <div class="row"><span>产生时间</span><span>{{ item.item.event_time || '未记录' }}</span></div>
          <div class="row"><span>时长</span><span>{{ fmtDuration(item.item.duration) }}</span></div>
          <div class="row"><span>文件大小</span><span>{{ fmtSize(item.item.size) }}</span></div>
          <div class="row"><span>保存时间</span><span>{{ item.item.saved_time }}</span></div>
          <div class="row"><span>云端 fileId</span><span>{{ item.item.file_id || '未记录' }}</span></div>
        </div>
      </template>
    </div>
    <template #footer>
      <el-button v-if="item && item.needs_transcode" @click="transcodeOne">转为可播格式</el-button>
      <el-button v-if="item" @click="share"><el-icon><Share /></el-icon>分享</el-button>
      <el-button v-if="item" @click="del" type="danger" plain><el-icon><Delete /></el-icon>删除</el-button>
      <el-button v-if="item" type="primary" tag="a" :href="item.item.download_url"><el-icon><Download /></el-icon>下载录像</el-button>
    </template>
  </el-dialog>`,
};

/* ---------------- 监控首页 ---------------- */
const DashboardView = {
  setup() {
    const data = ref(null);
    const loading = ref(true);
    const chartEl = ref(null);
    const gpu = ref(null);
    let chart = null;
    let gpuTimer = null;

    async function loadGpu() {
      try { gpu.value = await api('/api/gpu'); } catch (e) { /* GPU 面板静默失败 */ }
    }

    async function load() {
      loading.value = true;
      try {
        data.value = await api('/api/dashboard');
        store.unread = data.value.stats.unread;
        store.daemon = data.value.recording.daemon;
        store.mi_logged_in = data.value.system.mi_logged_in;
        renderChart();
      } catch (e) { ElMessage.error(e.message); }
      finally { loading.value = false; }
    }
    function renderChart() {
      nextTick(() => {
        if (!chartEl.value || !data.value) return;
        if (!chart) chart = echarts.init(chartEl.value);
        const t = data.value.trend || [];
        chart.setOption({
          grid: { left: 10, right: 14, top: 18, bottom: 6, containLabel: true },
          tooltip: { trigger: 'axis', backgroundColor: '#131a29', borderColor: 'rgba(148,170,210,.2)', textStyle: { color: '#eaf0fb' } },
          xAxis: {
            type: 'category', data: t.map(x => x.label), boundaryGap: false,
            axisLine: { lineStyle: { color: 'rgba(148,170,210,.18)' } },
            axisLabel: { color: '#6b7994', fontSize: 11 }, axisTick: { show: false },
          },
          yAxis: {
            type: 'value', minInterval: 1,
            splitLine: { lineStyle: { color: 'rgba(148,170,210,.07)' } },
            axisLabel: { color: '#6b7994', fontSize: 11 },
          },
          series: [{
            type: 'line', smooth: true, symbol: 'circle', symbolSize: 6,
            data: t.map(x => x.count),
            lineStyle: { width: 2.5, color: '#5b8cff' },
            itemStyle: { color: '#5b8cff', borderColor: '#0b0f19', borderWidth: 2 },
            areaStyle: {
              color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
                { offset: 0, color: 'rgba(91,140,255,.38)' },
                { offset: 1, color: 'rgba(91,140,255,0)' },
              ]),
            },
          }],
        });
      });
    }
    function resize() { if (chart) chart.resize(); }
    function go(p) { location.hash = p; }
    onMounted(() => { load(); loadGpu(); gpuTimer = setInterval(loadGpu, 5000); window.addEventListener('resize', resize); });
    onUnmounted(() => { window.removeEventListener('resize', resize); if (chart) chart.dispose(); if (gpuTimer) clearInterval(gpuTimer); });
    watch(() => store.rev, load);

    const devicePill = computed(() => {
      const d = data.value && data.value.device;
      if (!d || d.online === null) return { cls: '', text: '设备状态未知' };
      return d.online ? { cls: 'ok', text: '设备在线' } : { cls: 'bad', text: '设备离线' };
    });
    return { data, loading, chartEl, gpu, load, store, devicePill, fmtSize, fmtDuration, catIcon, catLabel, fmtUptime, openPlayer,
             batClass, batText, fmtClock, go };
  },
  template: `
  <div v-loading="loading">
    <div class="page-head">
      <div>
        <div class="title">{{ data ? data.system.name : '监控首页' }}</div>
        <div class="desc">智能锁视频监控与录像管理 · 实时掌握门前动态</div>
      </div>
      <div class="tools">
        <el-button @click="load"><el-icon><Refresh /></el-icon>刷新</el-button>
      </div>
    </div>

    <div class="stat-grid" v-if="data">
      <div class="stat clickable" title="查看今日录像" @click="go('/videos')">
        <div class="top"><span>今日录像</span><span class="ico"><el-icon><VideoCamera /></el-icon></span></div>
        <div class="num grad">{{ data.stats.today_videos }}</div>
        <div class="sub">今日产生的事件录像数量 <span class="go-hint">查看 ›</span></div>
      </div>
      <div class="stat clickable" title="查看事件记录" @click="go('/events')">
        <div class="top"><span>今日事件</span><span class="ico"><el-icon><Bell /></el-icon></span></div>
        <div class="num">{{ data.stats.today_events }}</div>
        <div class="sub">门铃 / 开门 / 异常等事件 <span class="go-hint">查看 ›</span></div>
      </div>
      <div class="stat clickable" title="查看全部录像" @click="go('/videos')">
        <div class="top"><span>录像总数</span><span class="ico"><el-icon><Files /></el-icon></span></div>
        <div class="num">{{ data.stats.total_videos }}</div>
        <div class="sub">累计 {{ data.stats.total_size_text }} <span class="go-hint">查看 ›</span></div>
      </div>
      <div class="stat clickable" title="查看存储管理" @click="go('/storage')">
        <div class="top"><span>存储占用</span><span class="ico"><el-icon><Coin /></el-icon></span></div>
        <div class="num">{{ data.storage.percent }}<small style="font-size:15px">%</small></div>
        <div class="sub">剩余 {{ data.storage.free_text }} / 共 {{ data.storage.total_text }} <span class="go-hint">查看 ›</span></div>
      </div>
    </div>

    <div class="dash-grid" v-if="data">
      <div class="dash-left">
        <div class="hero">
          <div class="bg" v-if="data.latest_video" :style="{ backgroundImage: 'url(' + data.latest_video.thumb_url + ')' }"></div>
          <div class="veil"></div>
          <div class="body">
            <div class="tagline">LATEST RECORDING</div>
            <template v-if="data.latest_video">
              <h2>{{ data.latest_video.event_label }}</h2>
              <div class="meta">
                <span>{{ data.latest_video.event_time }}</span>
                <span>时长 {{ fmtDuration(data.latest_video.duration) }}</span>
                <span>{{ fmtSize(data.latest_video.size) }}</span>
              </div>
              <button class="play-big" @click="openPlayer(data.latest_video.rel)">
                <el-icon><VideoPlay /></el-icon>
              </button>
            </template>
            <div v-else class="empty">暂无录像，可在「云端录像」下载或开启自动保存守护</div>
          </div>
        </div>

        <div class="panel panel-pad">
          <div class="panel-title"><span class="bar"></span>近 7 天录像趋势<span class="extra">按产生日期统计</span></div>
          <div ref="chartEl" style="height:210px"></div>
        </div>
      </div>

      <div class="dash-right">
        <div class="panel panel-pad">
          <div class="panel-title"><span class="bar"></span>设备状态</div>
          <div class="device-visual">
            <div class="device-orb"><el-icon><Lock /></el-icon></div>
            <div>
              <div class="device-name">{{ data.device.name }}</div>
              <div class="device-meta">
                {{ data.device.model || '型号未知' }} · {{ data.device.did || '未绑定' }}<br>
                固件 {{ data.device.firmware || '未知' }}
              </div>
            </div>
          </div>
          <div class="status-pills" style="margin-top:16px">
            <span class="pill" :class="devicePill.cls"><i class="led"></i>{{ devicePill.text }}</span>
            <span class="pill" :class="data.system.mi_logged_in ? 'ok' : 'warn'"><i class="led"></i>小米云{{ data.system.mi_logged_in ? '已连接' : '未登录' }}</span>
            <span class="pill" :class="data.storage.connected ? 'ok' : 'bad'"><i class="led"></i>{{ data.storage.nas_label }}{{ data.storage.connected ? '正常' : '离线' }}</span>
            <span class="pill" v-if="data.device.battery && data.device.battery.lock"
                  :class="batClass(data.device.battery.lock.value) === 'ok' ? 'ok' : (batClass(data.device.battery.lock.value) === 'mid' ? 'warn' : 'bad')">
              <i class="led"></i>门锁电量 {{ data.device.battery.lock.value }}%
            </span>
          </div>
          <div class="bat-list" v-if="data.device.battery && (data.device.battery.lock || data.device.battery.doorbell)">
            <div class="bat-line" v-if="data.device.battery.lock">
              <span class="nm">门锁电量</span>
              <span class="bat-shell"><i class="bat-fill" :class="batClass(data.device.battery.lock.value)" :style="{ width: data.device.battery.lock.value + '%' }"></i></span>
              <span class="pct" :class="batClass(data.device.battery.lock.value)">{{ batText(data.device.battery.lock.value) }}</span>
              <span class="upd">{{ fmtClock(data.device.battery.lock.update) }} 更新</span>
            </div>
            <div class="bat-line" v-if="data.device.battery.doorbell">
              <span class="nm">门铃电量</span>
              <span class="bat-shell"><i class="bat-fill" :class="batClass(data.device.battery.doorbell.value)" :style="{ width: data.device.battery.doorbell.value + '%' }"></i></span>
              <span class="pct" :class="batClass(data.device.battery.doorbell.value)">{{ batText(data.device.battery.doorbell.value) }}</span>
              <span class="upd">{{ fmtClock(data.device.battery.doorbell.update) }} 更新</span>
            </div>
          </div>
        </div>

        <div class="panel panel-pad">
          <div class="panel-title"><span class="bar"></span>存储状态<span class="extra">{{ data.storage.nas_label }}</span></div>
          <div class="storage-ring">
            <el-progress type="circle" :percentage="data.storage.percent" :width="108" :stroke-width="8"
                         :color="data.storage.warning ? '#ff9a6b' : '#5b8cff'">
              <template #default="{ percentage }">
                <div style="font-size:19px;font-weight:700">{{ percentage }}%</div>
                <div style="font-size:11px;color:#6b7994">已使用</div>
              </template>
            </el-progress>
            <div class="txt" style="flex:1">
              <div class="k">剩余可用</div>
              <div class="v">{{ data.storage.free_text }}</div>
              <div class="mini-bar" :class="{ warn: data.storage.warning }"><i :style="{ width: data.storage.percent + '%' }"></i></div>
              <div class="k" style="margin-top:10px">录像 {{ data.storage.recordings_text }} · {{ data.storage.recordings_count }} 个</div>
            </div>
          </div>
          <div class="status-pills" style="margin-top:14px">
            <span class="pill" :class="'ok'"><i class="led"></i>录像服务{{ data.recording.status }}</span>
            <span class="pill" :class="data.recording.daemon ? 'ok' : ''"><i class="led"></i>自动保存{{ data.recording.daemon ? '运行中' : '已停止' }}</span>
          </div>
        </div>

        <div class="panel panel-pad" v-if="gpu">
          <div class="panel-title"><span class="bar"></span>GPU 核显<span class="extra" v-if="gpu.available">{{ gpu.freq_mhz }} / {{ gpu.max_mhz }} MHz</span></div>
          <template v-if="gpu.available">
            <div class="mini-bar" style="height:8px;margin-top:8px"><i :style="{ width: gpu.load + '%' }"></i></div>
            <div style="display:flex;justify-content:space-between;font-size:12px;color:#6b7994;margin-top:6px">
              <span>占用估算 {{ gpu.load }}%</span>
              <span v-if="gpu.vram_total">显存 {{ Math.round(gpu.vram_used/1048576) }} / {{ Math.round(gpu.vram_total/1048576) }} MB</span>
            </div>
          </template>
          <div v-else style="font-size:13px;color:#6b7994;padding:4px 0">{{ gpu.reason || '未检测到核显' }}</div>
          <div class="status-pills" style="margin-top:12px">
            <span class="pill" :class="gpu.available && gpu.load > 60 ? 'ok' : ''"><i class="led"></i>{{ gpu.available ? '空闲降频 · 转码/AI 任务时趋近满频' : '转码与 AI 将回退 CPU' }}</span>
          </div>
        </div>

        <div class="panel panel-pad">
          <div class="panel-title"><span class="bar"></span>最近事件<span class="extra">{{ data.recent_events.length }} 条</span></div>
          <div v-if="!data.recent_events.length" style="color:#6b7994;font-size:13px;padding:8px 0">暂无事件</div>
          <div v-for="ev in data.recent_events" :key="ev.rel" class="event-row" @click="openPlayer(ev.rel)">
            <div class="event-ico" :class="ev.category"><el-icon><component :is="catIcon(ev.category)" /></el-icon></div>
            <div>
              <div class="t">{{ ev.event_label }}</div>
              <div class="s">{{ ev.event_time }}</div>
            </div>
            <div class="go">播放 ›</div>
          </div>
        </div>
      </div>
    </div>
  </div>`,
};

/* ---------------- 录像管理 ---------------- */
const VideosView = {
  setup() {
    const items = ref([]);
    const total = ref(0);
    const page = ref(1);
    const pageSize = ref(24);
    const loading = ref(false);
    const dateRange = ref(null);
    const filters = reactive({ category: '', q: '' });
    const selected = reactive(new Set());

    async function load() {
      loading.value = true;
      try {
        const p = new URLSearchParams({ page: page.value, page_size: pageSize.value, q: filters.q, category: filters.category });
        if (dateRange.value && dateRange.value[0]) { p.set('date_from', dateRange.value[0]); p.set('date_to', dateRange.value[1]); }
        const d = await api('/api/videos?' + p.toString());
        items.value = d.items;
        total.value = d.total;
      } catch (e) { ElMessage.error(e.message); }
      finally { loading.value = false; }
    }
    function search() { page.value = 1; load(); }
    function reset() { dateRange.value = null; filters.category = ''; filters.q = ''; page.value = 1; load(); }
    function toggle(rel, checked) { if (checked) selected.add(rel); else selected.delete(rel); }
    function toggleAll(checked) { items.value.forEach(i => checked ? selected.add(i.rel) : selected.delete(i.rel)); }
    function clearSel() { selected.clear(); }

    async function batchDelete() {
      try {
        await ElMessageBox.confirm(`确定将选中的 ${selected.size} 个录像移入回收站吗？`, '批量删除', { type: 'warning' });
        const r = await api('/api/videos/delete', { method: 'POST', body: { rels: [...selected] } });
        ElMessage.success(`已移入回收站 ${r.ok} 个`);
        clearSel(); load(); bump();
      } catch (e) { if (e !== 'cancel') ElMessage.error(e.message || '操作失败'); }
    }
    async function batchDownload() {
      try {
        const r = await fetch('/api/videos/zip', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ rels: [...selected] }),
        });
        if (!r.ok) throw new Error('打包下载失败');
        const blob = await r.blob();
        const a = document.createElement('a');
        a.href = URL.createObjectURL(blob);
        a.download = 'lock_videos.zip';
        a.click();
        URL.revokeObjectURL(a.href);
        ElMessage.success('已开始下载压缩包');
      } catch (e) { ElMessage.error(e.message); }
    }
    onMounted(load);
    watch(() => store.rev, load);
    const allChecked = computed(() => items.value.length > 0 && items.value.every(i => selected.has(i.rel)));

    return { items, total, page, pageSize, loading, dateRange, filters, selected, load, search, reset,
             toggle, toggleAll, clearSel, batchDelete, batchDownload, allChecked,
             fmtSize, fmtDuration, openPlayer, store };
  },
  template: `
  <div>
    <div class="page-head">
      <div><div class="title">录像管理</div><div class="desc">共 {{ total }} 个录像 · 支持筛选、播放、下载与批量清理</div></div>
      <div class="tools">
        <el-button tag="a" href="/api/videos/export"><el-icon><Download /></el-icon>导出记录</el-button>
      </div>
    </div>

    <div class="panel panel-pad" style="margin-bottom:16px">
      <div class="filter-bar">
        <el-date-picker v-model="dateRange" type="daterange" value-format="YYYY-MM-DD"
                        start-placeholder="开始日期" end-placeholder="结束日期" style="width:260px" />
        <el-select v-model="filters.category" placeholder="全部事件" style="width:150px" @change="search">
          <el-option label="全部事件" value="" />
          <el-option label="门铃" value="doorbell" />
          <el-option label="人体检测" value="motion" />
          <el-option label="开门" value="unlock" />
          <el-option label="异常" value="alarm" />
          <el-option label="录像" value="record" />
        </el-select>
        <el-input v-model="filters.q" class="grow" placeholder="搜索文件名 / 事件 / fileId" clearable @keyup.enter="search" @clear="search">
          <template #prefix><el-icon><Search /></el-icon></template>
        </el-input>
        <el-button type="primary" @click="search">查询</el-button>
        <el-button @click="reset">重置</el-button>
      </div>
    </div>

    <div v-loading="loading">
      <el-empty v-if="!items.length" description="没有符合条件的录像" />
      <div class="video-grid" v-else>
        <div v-for="it in items" :key="it.rel" class="vcard" :class="{ selected: selected.has(it.rel) }">
          <div class="vthumb" @click="openPlayer(it.rel)">
            <img loading="lazy" :src="it.thumb_url" alt="" />
            <div class="overlay"></div>
            <span class="type-chip">{{ it.event_label }}</span>
            <div class="sel-box" @click.stop>
              <el-checkbox :model-value="selected.has(it.rel)" @change="v => toggle(it.rel, v)" />
            </div>
            <span class="dur">{{ fmtDuration(it.duration) }}</span>
            <div class="play"><el-icon><VideoPlay /></el-icon></div>
          </div>
          <div class="vmeta">
            <div class="t">{{ it.prod_day }}</div>
            <div class="s">
              <span>{{ it.event_time ? it.event_time.slice(11) : '时间未知' }}</span>
              <span>{{ fmtSize(it.size) }}</span>
              <span>{{ it.source === 'cloud' ? '云端' : '本地' }}</span>
            </div>
          </div>
        </div>
      </div>

      <div class="batch-bar" v-if="selected.size">
        <el-checkbox :model-value="allChecked" @change="toggleAll">全选本页</el-checkbox>
        <span class="count">已选择 {{ selected.size }} 个录像</span>
        <span style="flex:1"></span>
        <el-button size="small" @click="clearSel">取消</el-button>
        <el-button size="small" type="primary" @click="batchDownload"><el-icon><Download /></el-icon>批量下载</el-button>
        <el-button size="small" type="danger" plain @click="batchDelete"><el-icon><Delete /></el-icon>批量删除</el-button>
      </div>

      <el-pagination v-model:current-page="page" v-model:page-size="pageSize" :total="total"
                     layout="total, sizes, prev, pager, next" :page-sizes="[12, 24, 48, 96]"
                     @current-change="load" @size-change="search" />
    </div>
  </div>`,
};

/* ---------------- 事件记录 ---------------- */
const EventsView = {
  setup() {
    const items = ref([]);
    const total = ref(0);
    const page = ref(1);
    const pageSize = ref(20);
    const loading = ref(false);
    const dateRange = ref(null);
    const filters = reactive({ category: '', q: '' });

    async function load() {
      loading.value = true;
      try {
        const p = new URLSearchParams({ page: page.value, page_size: pageSize.value, q: filters.q, category: filters.category });
        if (dateRange.value && dateRange.value[0]) { p.set('date_from', dateRange.value[0]); p.set('date_to', dateRange.value[1]); }
        const d = await api('/api/events?' + p.toString());
        items.value = d.items; total.value = d.total;
      } catch (e) { ElMessage.error(e.message); }
      finally { loading.value = false; }
    }
    function search() { page.value = 1; load(); }
    function reset() { dateRange.value = null; filters.category = ''; filters.q = ''; search(); }
    function rowClick(row) { openPlayer(row.rel); }
    onMounted(load);
    watch(() => store.rev, load);
    return { items, total, page, pageSize, loading, dateRange, filters, load, search, reset, rowClick, fmtSize, fmtDuration, catLabel };
  },
  template: `
  <div>
    <div class="page-head">
      <div><div class="title">事件记录</div><div class="desc">门铃、人体检测、开门与异常事件，点击任意事件可直接定位播放对应录像</div></div>
    </div>
    <div class="panel panel-pad" style="margin-bottom:16px">
      <div class="filter-bar">
        <el-date-picker v-model="dateRange" type="daterange" value-format="YYYY-MM-DD"
                        start-placeholder="开始日期" end-placeholder="结束日期" style="width:260px" />
        <el-select v-model="filters.category" placeholder="全部类型" style="width:150px" @change="search">
          <el-option label="全部类型" value="" />
          <el-option label="门铃" value="doorbell" />
          <el-option label="人体检测" value="motion" />
          <el-option label="开门" value="unlock" />
          <el-option label="异常" value="alarm" />
          <el-option label="录像" value="record" />
        </el-select>
        <el-input v-model="filters.q" class="grow" placeholder="搜索事件" clearable @keyup.enter="search" @clear="search">
          <template #prefix><el-icon><Search /></el-icon></template>
        </el-input>
        <el-button type="primary" @click="search">查询</el-button>
        <el-button @click="reset">重置</el-button>
      </div>
    </div>
    <div class="panel">
      <el-table :data="items" v-loading="loading" @row-click="rowClick" style="width:100%" :row-style="{ cursor: 'pointer' }">
        <el-table-column prop="time" label="发生时间" width="180" />
        <el-table-column label="事件类型" width="140">
          <template #default="{ row }"><el-tag effect="dark" :type="row.category === 'alarm' ? 'danger' : (row.category === 'doorbell' ? 'primary' : 'info')">{{ row.type }}</el-tag></template>
        </el-table-column>
        <el-table-column label="时长" width="100">
          <template #default="{ row }">{{ fmtDuration(row.duration) }}</template>
        </el-table-column>
        <el-table-column prop="size_text" label="大小" width="110" />
        <el-table-column prop="status" label="状态" width="110">
          <template #default="{ row }"><span style="color:#6ee7c2">● {{ row.status }}</span></template>
        </el-table-column>
        <el-table-column label="操作" width="180">
          <template #default="{ row }">
            <el-button size="small" type="primary" text @click.stop="rowClick(row)"><el-icon><VideoPlay /></el-icon>播放</el-button>
          </template>
        </el-table-column>
      </el-table>
      <div class="panel-pad">
        <el-pagination v-model:current-page="page" v-model:page-size="pageSize" :total="total"
                       layout="total, prev, pager, next" @current-change="load" />
      </div>
    </div>
  </div>`,
};

/* ---------------- 存储管理 ---------------- */
const StorageView = {
  setup() {
    const data = ref(null);
    const loading = ref(true);
    const saving = ref(false);
    const cfg = reactive({ retention_days: 0, space_warn_percent: 90, keep_recycle_days: 30 });
    const integrity = ref(null);
    const integrityOpen = ref(false);

    async function load() {
      loading.value = true;
      try {
        data.value = await api('/api/storage');
        Object.assign(cfg, data.value.config);
      } catch (e) { ElMessage.error(e.message); }
      finally { loading.value = false; }
    }
    async function save() {
      saving.value = true;
      try {
        await api('/api/storage/config', { method: 'POST', body: cfg });
        ElMessage.success('存储策略已保存');
        load();
      } catch (e) { ElMessage.error(e.message); }
      finally { saving.value = false; }
    }
    async function cleanup() {
      if (cfg.retention_days <= 0) { ElMessage.info('当前为永久保存模式，不会自动清理'); return; }
      try {
        await ElMessageBox.confirm(`将把超过 ${cfg.retention_days} 天的录像移入回收站，是否继续？`, '立即清理', { type: 'warning' });
        const r = await api('/api/storage/cleanup', { method: 'POST', body: { days: cfg.retention_days } });
        ElMessage.success(`已清理 ${r.moved} 个过期录像`);
        load(); bump();
      } catch (e) { if (e !== 'cancel') ElMessage.error(e.message || '操作失败'); }
    }
    async function checkIntegrity() {
      try {
        integrity.value = await api('/api/storage/integrity', { method: 'POST' });
        integrityOpen.value = true;
      } catch (e) { ElMessage.error(e.message); }
    }
    onMounted(load);
    return { data, loading, saving, cfg, save, cleanup, checkIntegrity, integrity, integrityOpen, fmtSize, store };
  },
  template: `
  <div v-loading="loading">
    <div class="page-head">
      <div><div class="title">存储管理</div><div class="desc">录像存储在 {{ data ? data.stats.nas_label : 'NAS' }}，支持保留策略与自动清理</div></div>
      <div class="tools"><el-button @click="load"><el-icon><Refresh /></el-icon>刷新</el-button></div>
    </div>

    <template v-if="data">
      <div class="stat-grid">
        <div class="stat">
          <div class="top"><span>总容量</span><span class="ico"><el-icon><Coin /></el-icon></span></div>
          <div class="num">{{ data.stats.total_text }}</div><div class="sub">{{ data.stats.save_dir }}</div>
        </div>
        <div class="stat">
          <div class="top"><span>已使用</span><span class="ico"><el-icon><DataLine /></el-icon></span></div>
          <div class="num">{{ data.stats.percent }}<small style="font-size:15px">%</small></div>
          <div class="sub">{{ data.stats.used_text }}</div>
        </div>
        <div class="stat">
          <div class="top"><span>剩余可用</span><span class="ico"><el-icon><FolderOpened /></el-icon></span></div>
          <div class="num grad">{{ data.stats.free_text }}</div><div class="sub">低于阈值将触发提醒</div>
        </div>
        <div class="stat">
          <div class="top"><span>录像占用</span><span class="ico"><el-icon><Files /></el-icon></span></div>
          <div class="num">{{ data.stats.recordings_text }}</div>
          <div class="sub">{{ data.stats.recordings_count }} 个录像 · 回收站 {{ data.stats.recycle_text }}</div>
        </div>
      </div>

      <div class="dash-grid">
        <div class="panel panel-pad">
          <div class="panel-title"><span class="bar"></span>存储策略</div>
          <el-form label-position="left" label-width="140px">
            <el-form-item label="录像保留天数">
              <el-input-number v-model="cfg.retention_days" :min="0" :max="3650" />
              <span style="margin-left:10px;color:#6b7994;font-size:12px">0 = 永久保存；大于 0 时超期自动移入回收站</span>
            </el-form-item>
            <el-form-item label="空间告警阈值">
              <el-input-number v-model="cfg.space_warn_percent" :min="50" :max="99" />
              <span style="margin-left:10px;color:#6b7994;font-size:12px">%</span>
            </el-form-item>
            <el-form-item label="回收站保留天数">
              <el-input-number v-model="cfg.keep_recycle_days" :min="1" :max="365" />
            </el-form-item>
            <el-form-item>
              <el-button type="primary" :loading="saving" @click="save">保存策略</el-button>
              <el-button @click="cleanup" :disabled="cfg.retention_days <= 0"><el-icon><Delete /></el-icon>立即清理过期录像</el-button>
              <el-button @click="checkIntegrity"><el-icon><CircleCheck /></el-icon>完整性检查</el-button>
            </el-form-item>
          </el-form>
          <div class="mini-bar" :class="{ warn: data.stats.warning }" style="margin-top:6px">
            <i :style="{ width: data.stats.percent + '%' }"></i>
          </div>
          <div style="color:#6b7994;font-size:12px;margin-top:8px">
            已用 {{ data.stats.used_text }} / 共 {{ data.stats.total_text }} ·
            当前策略：{{ cfg.retention_days > 0 ? '保留 ' + cfg.retention_days + ' 天' : '永久保存（不自动清理）' }} ·
            {{ data.stats.warning ? '空间不足，建议清理' : '空间充足' }}
          </div>
        </div>

        <div class="panel panel-pad">
          <div class="panel-title"><span class="bar"></span>存储日志<span class="extra">最近 120 条</span></div>
          <el-table :data="data.logs" height="330" style="width:100%">
            <el-table-column prop="time" label="时间" width="150" />
            <el-table-column label="动作" width="90">
              <template #default="{ row }">
                <el-tag size="small" :type="row.ok ? 'success' : 'danger'">{{ row.action }}</el-tag>
              </template>
            </el-table-column>
            <el-table-column prop="rel" label="文件 / 说明" show-overflow-tooltip />
          </el-table>
        </div>
      </div>
    </template>

    <el-dialog v-model="integrityOpen" title="文件完整性检查" width="560px">
      <template v-if="integrity">
        <div v-if="integrity.ok" style="color:#6ee7c2;font-size:15px"><el-icon><CircleCheck /></el-icon> 全部 {{ integrity.checked }} 个录像文件完整</div>
        <template v-else>
          <p style="color:#ff9aab">发现异常文件（不会展示未完成写入的录像）</p>
          <p>缺失 {{ integrity.missing.length }} 个，空文件 {{ integrity.empty.length }} 个</p>
          <div class="log-box" style="max-height:220px">{{ integrity.missing.concat(integrity.empty).join('\\n') }}</div>
        </template>
      </template>
    </el-dialog>
  </div>`,
};

/* ---------------- 设备管理 ---------------- */
const DevicesView = {
  setup() {
    const data = ref(null);
    const loading = ref(true);
    const testing = ref(false);
    async function load(scan) {
      loading.value = true;
      try { data.value = await api('/api/devices' + (scan ? '?scan=true' : '')); }
      catch (e) { ElMessage.error(e.message); }
      finally { loading.value = false; }
    }
    async function pick(row) {
      try {
        await api('/api/devices/pick', { method: 'POST', body: { did: row.did, model: row.model } });
        ElMessage.success('已切换当前设备');
        load();
      } catch (e) { ElMessage.error(e.message); }
    }
    async function test() {
      testing.value = true;
      try {
        const r = await api('/api/devices/test', { method: 'POST' });
        r.ok ? ElMessage.success(r.message) : ElMessage.warning(r.message);
      } catch (e) { ElMessage.error(e.message); }
      finally { testing.value = false; }
    }
    onMounted(() => load(false));
    return { data, loading, testing, load, pick, test, store, batClass, batText, fmtClock };
  },
  template: `
  <div v-loading="loading">
    <div class="page-head">
      <div><div class="title">设备管理</div><div class="desc">管理已接入的智能锁设备，查看状态与固件信息</div></div>
      <div class="tools">
        <el-button @click="load(true)"><el-icon><Refresh /></el-icon>扫描设备</el-button>
        <el-button type="primary" :loading="testing" @click="test"><el-icon><Connection /></el-icon>测试连接</el-button>
      </div>
    </div>

    <div v-if="data">
      <div class="panel panel-pad" style="margin-bottom:16px">
        <div class="panel-title"><span class="bar"></span>当前设备</div>
        <div v-if="data.current" class="device-visual">
          <div class="device-orb"><el-icon><Lock /></el-icon></div>
          <div style="flex:1">
            <div class="device-name">{{ data.current.name }}</div>
            <div class="device-meta">
              {{ data.current.model || '型号未知' }} · did {{ data.current.did || '未绑定' }}<br>
              固件 {{ data.current.firmware || '未知' }}
            </div>
          </div>
          <span class="pill" :class="data.current.online ? 'ok' : (data.current.online === null ? '' : 'bad')">
            <i class="led"></i>{{ data.current.online ? '在线' : (data.current.online === null ? '状态未知' : '离线') }}
          </span>
        </div>
        <div class="bat-list" v-if="data.current && data.current.battery && (data.current.battery.lock || data.current.battery.doorbell)">
          <div class="bat-line" v-if="data.current.battery.lock">
            <span class="nm">门锁电量</span>
            <span class="bat-shell"><i class="bat-fill" :class="batClass(data.current.battery.lock.value)" :style="{ width: data.current.battery.lock.value + '%' }"></i></span>
            <span class="pct" :class="batClass(data.current.battery.lock.value)">{{ batText(data.current.battery.lock.value) }}</span>
            <span class="upd">{{ fmtClock(data.current.battery.lock.update) }} 更新</span>
          </div>
          <div class="bat-line" v-if="data.current.battery.doorbell">
            <span class="nm">门铃电量</span>
            <span class="bat-shell"><i class="bat-fill" :class="batClass(data.current.battery.doorbell.value)" :style="{ width: data.current.battery.doorbell.value + '%' }"></i></span>
            <span class="pct" :class="batClass(data.current.battery.doorbell.value)">{{ batText(data.current.battery.doorbell.value) }}</span>
            <span class="upd">{{ fmtClock(data.current.battery.doorbell.update) }} 更新</span>
          </div>
        </div>
        <el-alert v-if="!data.logged_in" type="warning" :closable="false" show-icon
                  title="小米账号未登录，无法获取设备状态。请前往「云端录像」完成登录。" style="margin-top:8px" />
      </div>

      <div class="panel">
        <div class="panel-pad" style="padding-bottom:6px">
          <div class="panel-title" style="margin-bottom:4px"><span class="bar"></span>账号下设备<span class="extra">{{ data.devices.length }} 台</span></div>
        </div>
        <el-table :data="data.devices" style="width:100%">
          <el-table-column prop="name" label="设备名称" min-width="160" />
          <el-table-column prop="model" label="型号" min-width="150" />
          <el-table-column prop="did" label="设备 ID" min-width="140" />
          <el-table-column prop="firmware" label="固件" width="130" />
          <el-table-column label="电量" width="90">
            <template #default="{ row }">
              <span v-if="data.current && row.did === data.current.did && data.current.battery && data.current.battery.lock"
                    class="pct" :class="batClass(data.current.battery.lock.value)">
                {{ data.current.battery.lock.value }}%
              </span>
              <span v-else style="color:#6b7994">—</span>
            </template>
          </el-table-column>
          <el-table-column label="状态" width="100">
            <template #default="{ row }">
              <el-tag size="small" :type="row.online ? 'success' : 'info'">{{ row.online ? '在线' : '离线' }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="120">
            <template #default="{ row }">
              <el-button size="small" type="primary" text
                         :disabled="data.current && row.did === data.current.did" @click="pick(row)">
                {{ data.current && row.did === data.current.did ? '使用中' : '设为当前' }}
              </el-button>
            </template>
          </el-table-column>
        </el-table>
        <el-empty v-if="!data.devices.length" :description="data.logged_in ? (data.error || '未获取到设备') : '请先登录小米账号'" />
      </div>
    </div>
  </div>`,
};

/* ---------------- 消息通知 ---------------- */
const NotificationsView = {
  setup() {
    const items = ref([]);
    const unread = ref(0);
    const loading = ref(true);
    const filter = ref('all');
    const shown = computed(() => {
      if (filter.value === 'gpu') return items.value.filter(x => x.kind === 'gpu' || /GPU/i.test(x.title || ''));
      if (filter.value === 'unread') return items.value.filter(x => !x.read);
      return items.value;
    });
    const gpuCount = computed(() => items.value.filter(x => x.kind === 'gpu' || /GPU/i.test(x.title || '')).length);
    let timer = null;
    async function load(silent = false) {
      if (!silent) loading.value = true;
      try {
        const d = await api('/api/notifications');
        items.value = d.items; unread.value = d.unread; store.unread = d.unread;
        if (d.items && d.items.length) store.lastNotifyTs = Number(d.items[0].ts || store.lastNotifyTs);
      } catch (e) { if (!silent) ElMessage.error(e.message); }
      finally { loading.value = false; }
    }
    async function readAll() {
      await api('/api/notifications/read', { method: 'POST', body: { all: true } });
      load(true);
    }
    async function clearAll() {
      try {
        await ElMessageBox.confirm('确定清空全部通知吗？', '清空通知', { type: 'warning' });
        await api('/api/notifications/clear', { method: 'POST' });
        load();
      } catch (e) { if (e !== 'cancel') ElMessage.error(e.message || '操作失败'); }
    }
    function iconOf(n) { return { success: 'CircleCheck', info: 'InfoFilled', warning: 'Warning', error: 'CircleClose' }[n.level] || 'Bell'; }
    function isGpu(n) { return n.kind === 'gpu' || /GPU/i.test(n.title || ''); }
    function openDiagnostics() { location.hash = '/tasks'; }
    onMounted(() => { load(); timer = setInterval(() => load(true), 5000); });
    onUnmounted(() => { if (timer) clearInterval(timer); });
    return { items, shown, unread, gpuCount, filter, loading, load, readAll, clearAll, iconOf, isGpu, openDiagnostics };
  },
  template: `
  <div v-loading="loading">
    <div class="page-head">
      <div><div class="title">消息通知</div><div class="desc">录像保存、存储告警、GPU 调用异常与设备异常等系统通知</div></div>
      <div class="tools">
        <el-button @click="readAll" :disabled="!unread">全部标为已读</el-button>
        <el-button @click="clearAll" plain>清空通知</el-button>
      </div>
    </div>
    <div style="display:flex;align-items:center;gap:8px;margin-bottom:12px;flex-wrap:wrap">
      <el-radio-group v-model="filter" size="small">
        <el-radio-button value="all">全部（{{ items.length }}）</el-radio-button>
        <el-radio-button value="unread">未读（{{ unread }}）</el-radio-button>
        <el-radio-button value="gpu">GPU 异常（{{ gpuCount }}）</el-radio-button>
      </el-radio-group>
      <el-button v-if="gpuCount" size="small" type="warning" plain @click="openDiagnostics">查看 GPU 诊断与原因</el-button>
    </div>
    <div class="panel">
      <div v-if="!shown.length"><el-empty description="暂无通知" /></div>
      <div v-for="n in shown" :key="n.id" class="notice-item">
        <div class="nico" :class="n.level"><el-icon><component :is="iconOf(n)" /></el-icon></div>
        <div style="flex:1">
          <div class="nt">
            <span v-if="!n.read" class="unread-dot"></span>{{ n.title }}
            <el-tag v-if="isGpu(n)" size="small" type="danger" effect="plain" style="margin-left:8px">GPU 异常</el-tag>
          </div>
          <div class="nm">{{ n.message }}</div>
          <div class="ntime">{{ n.time }}
            <el-button v-if="isGpu(n)" link type="warning" size="small" style="margin-left:10px" @click="openDiagnostics">查看诊断详情</el-button>
          </div>
        </div>
      </div>
    </div>
  </div>`,
};

/* ---------------- 云端录像 ---------------- */
const CloudView = {
  setup() {
    const status = ref(null);
    const events = ref([]);
    const days = ref(7);
    const loading = ref(false);
    const loginForm = reactive({ username: '', password: '' });
    const code = ref('');
    const icode = ref('');
    const importText = ref('');
    const interval = ref(60);
    const busy = ref(false);
    let timer = null;

    async function loadStatus() {
      try {
        status.value = await api('/api/cloud/status');
        store.mi_logged_in = status.value.mi.logged_in;
        store.daemon = !!status.value.daemon;
        if (status.value.interval) interval.value = status.value.interval;
      } catch (e) { /* ignore */ }
    }
    async function loadEvents() {
      if (!(status.value && status.value.mi.logged_in)) return;
      loading.value = true;
      try { events.value = (await api('/api/cloud/events?days=' + days.value)).items; }
      catch (e) { ElMessage.error(e.message); }
      finally { loading.value = false; }
    }
    async function refreshAll() { await loadStatus(); await loadEvents(); }

    async function doLogin() {
      busy.value = true;
      try {
        await api('/api/cloud/login', { method: 'POST', body: { ...loginForm } });
        await refreshAll();
      } catch (e) { ElMessage.error(e.message); }
      finally { busy.value = false; }
    }
    async function submitCaptcha() {
      busy.value = true;
      try {
        await api('/api/cloud/captcha', { method: 'POST', body: { code: code.value } });
        code.value = ''; await refreshAll();
      } catch (e) { ElMessage.error(e.message); }
      finally { busy.value = false; }
    }
    async function sendSms() {
      busy.value = true;
      try {
        await api('/api/cloud/verify-send', { method: 'POST', body: { icode: icode.value || null } });
        await loadStatus();
        ElMessage.success('验证码已发送');
      } catch (e) { ElMessage.error(e.message); }
      finally { busy.value = false; }
    }
    async function submitVerify() {
      busy.value = true;
      try {
        const r = await api('/api/cloud/verify-submit', { method: 'POST', body: { code: code.value } });
        if (r.step === 'ok') ElMessage.success('登录成功');
        code.value = ''; await refreshAll();
      } catch (e) { ElMessage.error(e.message); }
      finally { busy.value = false; }
    }
    async function doImport() {
      busy.value = true;
      try {
        await api('/api/cloud/import', { method: 'POST', body: { auth: importText.value } });
        ElMessage.success('已导入登录态');
        importText.value = ''; await refreshAll();
      } catch (e) { ElMessage.error(e.message); }
      finally { busy.value = false; }
    }
    async function logout() {
      await api('/api/cloud/logout', { method: 'POST' });
      events.value = []; await refreshAll();
    }
    async function download(row) {
      try {
        await api('/api/cloud/download', { method: 'POST', body: { file_id: row.file_id, create_ts: row.create_ts } });
        ElMessage.success('已加入下载队列');
        setTimeout(loadStatus, 800);
      } catch (e) { ElMessage.error(e.message); }
    }
    async function backfill() {
      try {
        await api('/api/cloud/backfill', { method: 'POST', body: { days: days.value } });
        ElMessage.success(`已开始回溯近 ${days.value} 天录像`);
        setTimeout(loadStatus, 800);
      } catch (e) { ElMessage.error(e.message); }
    }
    async function toggleDaemon(val) {
      try {
        await api('/api/cloud/daemon', { method: 'POST', body: { act: val ? 'on' : 'off', interval: interval.value } });
        store.daemon = val;
        ElMessage.success(val ? '自动保存守护已启动' : '自动保存守护已停止');
      } catch (e) { ElMessage.error(e.message); }
    }
    onMounted(async () => {
      await refreshAll();
      timer = setInterval(loadStatus, 4000);
    });
    onUnmounted(() => clearInterval(timer));
    const captchaSrc = computed(() => '/api/cloud/captcha-image?t=' + Date.now());
    return { status, events, days, loading, loginForm, code, icode, importText, interval, busy,
             loadStatus, loadEvents, refreshAll, doLogin, submitCaptcha, sendSms, submitVerify,
             doImport, logout, download, backfill, toggleDaemon, captchaSrc, store };
  },
  template: `
  <div>
    <div class="page-head">
      <div><div class="title">云端录像</div><div class="desc">直连小米云获取门锁事件录像，下载后保存到本地 / NAS</div></div>
      <div class="tools"><el-button @click="refreshAll"><el-icon><Refresh /></el-icon>刷新</el-button></div>
    </div>

    <div v-if="status">
      <div v-if="status.mi.logged_in" class="panel panel-pad" style="margin-bottom:16px">
        <div class="panel-title"><span class="bar"></span>小米账号<span class="extra">已登录</span></div>
        <div class="device-visual">
          <div class="device-orb"><el-icon><Cloudy /></el-icon></div>
          <div style="flex:1">
            <div class="device-name">{{ status.mi.username || '小米账号' }}</div>
            <div class="device-meta">已连接小米云，可下载云端事件录像</div>
          </div>
          <el-switch :model-value="store.daemon" active-text="自动保存守护" @change="toggleDaemon" />
          <el-button text type="danger" @click="logout">退出登录</el-button>
        </div>
      </div>

      <!-- 未登录：登录流程 -->
      <div v-else class="panel panel-pad" style="margin-bottom:16px">
        <div class="panel-title"><span class="bar"></span>登录小米账号</div>

        <template v-if="status.login_state.step === 'captcha'">
          <p style="color:#9aa8c0;font-size:13px">请输入图形验证码：</p>
          <img :src="captchaSrc" alt="验证码" style="border-radius:10px;border:1px solid rgba(148,170,210,.2);cursor:pointer" @click="loadStatus" />
          <div style="display:flex;gap:10px;margin-top:12px;max-width:360px">
            <el-input v-model="code" placeholder="验证码" @keyup.enter="submitCaptcha" />
            <el-button type="primary" :loading="busy" @click="submitCaptcha">提交</el-button>
          </div>
        </template>

        <template v-else-if="status.login_state.step === 'verify'">
          <p style="color:#9aa8c0;font-size:13px">
            {{ status.login_state.stage === 'sent' ? '验证码已发送到账号绑定手机，请查收短信。' : '需要二次验证，请先发送短信验证码。' }}
          </p>
          <div style="display:flex;gap:10px;margin-top:12px;max-width:420px;flex-wrap:wrap">
            <el-input v-model="icode" placeholder="图形验证码（如需要）" style="width:180px" />
            <el-button :loading="busy" @click="sendSms">发送短信验证码</el-button>
          </div>
          <div style="display:flex;gap:10px;margin-top:12px;max-width:360px">
            <el-input v-model="code" placeholder="6 位短信验证码" @keyup.enter="submitVerify" />
            <el-button type="primary" :loading="busy" @click="submitVerify">验证并登录</el-button>
          </div>
        </template>

        <template v-else>
          <el-tabs>
            <el-tab-pane label="账号密码登录">
              <div style="max-width:380px">
                <el-form label-position="top">
                  <el-form-item label="小米账号（手机号 / 邮箱）">
                    <el-input v-model="loginForm.username" placeholder="请输入账号" />
                  </el-form-item>
                  <el-form-item label="密码">
                    <el-input v-model="loginForm.password" type="password" show-password placeholder="密码（已记住可留空）" />
                  </el-form-item>
                  <el-button type="primary" :loading="busy" @click="doLogin">登录</el-button>
                </el-form>
              </div>
            </el-tab-pane>
            <el-tab-pane label="导入 HA 登录态（推荐）">
              <p style="color:#9aa8c0;font-size:12.5px;line-height:1.8">
                将 Home Assistant 中 xiaomi_miot 的登录凭证文件
                <code>/config/.storage/xiaomi_miot/auth-&lt;user_id&gt;-cn.json</code> 全部内容粘贴到下方，可免二次验证。
              </p>
              <el-input v-model="importText" type="textarea" :rows="6" placeholder='{"username":"...","service_token":"...","ssecurity":"..."}' />
              <el-button type="primary" :loading="busy" style="margin-top:12px" @click="doImport">导入并登录</el-button>
            </el-tab-pane>
          </el-tabs>
        </template>
      </div>

      <!-- 已登录：事件与操作 -->
      <div v-if="status.mi.logged_in">
        <div class="panel panel-pad" style="margin-bottom:16px">
          <div class="filter-bar" style="margin-bottom:0">
            <span style="color:#9aa8c0;font-size:13px">近</span>
            <el-input-number v-model="days" :min="1" :max="30" size="small" />
            <span style="color:#9aa8c0;font-size:13px">天</span>
            <el-button @click="loadEvents">查询云端</el-button>
            <el-button type="primary" @click="backfill">回溯下载近 {{ days }} 天</el-button>
            <span style="color:#6b7994;font-size:12px;margin-left:auto">小米云存储为循环覆盖，过期将无法下载</span>
          </div>
        </div>

        <div class="panel">
          <div class="panel-pad" style="padding-bottom:4px">
            <div class="panel-title" style="margin-bottom:6px"><span class="bar"></span>云端事件<span class="extra">{{ events.length }} 条</span></div>
          </div>
          <el-table :data="events" v-loading="loading" style="width:100%">
            <el-table-column prop="time" label="时间" width="180" />
            <el-table-column prop="event_type" label="事件类型" width="140" />
            <el-table-column label="fileId" min-width="200">
              <template #default="{ row }">{{ (row.file_id || '').slice(0, 24) }}…</template>
            </el-table-column>
            <el-table-column label="状态" width="100">
              <template #default="{ row }"><el-tag size="small" :type="row.saved ? 'success' : 'info'">{{ row.saved ? '已保存' : '云端' }}</el-tag></template>
            </el-table-column>
            <el-table-column label="操作" width="120">
              <template #default="{ row }">
                <el-button size="small" type="primary" text @click="download(row)">{{ row.saved ? '重新下载' : '下载' }}</el-button>
              </template>
            </el-table-column>
          </el-table>
          <el-empty v-if="!events.length && !loading" description="该时间段云端没有事件" />
        </div>

        <div class="panel panel-pad" style="margin-top:16px">
          <div class="panel-title"><span class="bar"></span>自动保存守护</div>
          <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap">
            <el-switch :model-value="store.daemon" @change="toggleDaemon" />
            <span style="color:#9aa8c0;font-size:13px">每</span>
            <el-input-number v-model="interval" :min="15" :max="3600" size="small" />
            <span style="color:#9aa8c0;font-size:13px">秒检查一次云端新事件并自动下载</span>
          </div>
        </div>

        <div class="panel panel-pad" style="margin-top:16px">
          <div class="panel-title"><span class="bar"></span>任务进度</div>
          <div v-if="!status.tasks.length" style="color:#6b7994;font-size:13px">暂无任务</div>
          <div v-for="t in status.tasks" :key="t.ts" class="kv-list">
            <div class="row">
              <span class="k">{{ t.name }}</span>
              <span class="v" :style="{ color: t.status.includes('失败') ? '#ff9aab' : (t.status === '完成' ? '#6ee7c2' : '#ffcf8a') }">{{ t.status }}</span>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>`,
};

/* ---------------- 回收站 ---------------- */
const RecycleView = {
  setup() {
    const items = ref([]);
    const keepDays = ref(30);
    const loading = ref(true);
    const prevDlg = reactive({ open: false, id: '', name: '' });
    async function load() {
      loading.value = true;
      try { const d = await api('/api/recycle'); items.value = d.items; keepDays.value = d.keep_days; }
      catch (e) { ElMessage.error(e.message); }
      finally { loading.value = false; }
    }
    function reasonType(r) {
      if (!r || r.includes('未记录')) return 'info';
      if (r.includes('无人')) return 'warning';
      if (r.includes('损坏')) return 'danger';
      if (r.includes('保留期')) return 'warning';
      return 'info';
    }
    function preview(row) {
      prevDlg.id = row.id;
      prevDlg.name = row.orig;
      prevDlg.open = true;
    }
    function closePrev() {
      prevDlg.open = false;
      prevDlg.id = '';
    }
    async function restore(row) {
      try {
        await api('/api/recycle/restore', { method: 'POST', body: { id: row.id } });
        ElMessage.success('已恢复'); load(); bump();
      } catch (e) { ElMessage.error(e.message); }
    }
    async function purge(row) {
      try {
        await ElMessageBox.confirm('彻底删除后无法恢复，确定吗？', '彻底删除', { type: 'warning' });
        await api('/api/recycle/delete', { method: 'POST', body: { id: row.id } });
        ElMessage.success('已彻底删除'); load();
      } catch (e) { if (e !== 'cancel') ElMessage.error(e.message || '操作失败'); }
    }
    onMounted(load);
    return { items, keepDays, loading, load, restore, purge, fmtSize, prevDlg, preview, closePrev, reasonType };
  },
  template: `
  <div v-loading="loading">
    <div class="page-head">
      <div><div class="title">回收站</div><div class="desc">删除的录像在此保留 {{ keepDays }} 天，超期自动彻底清理</div></div>
      <div class="tools"><el-button @click="load"><el-icon><Refresh /></el-icon>刷新</el-button></div>
    </div>
    <div class="panel">
      <el-table :data="items" style="width:100%">
        <el-table-column prop="orig" label="原文件" min-width="220" show-overflow-tooltip />
        <el-table-column label="删除原因" width="170">
          <template #default="{ row }">
            <el-tag :type="reasonType(row.reason)" size="small" effect="plain">{{ row.reason }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="大小" width="100"><template #default="{ row }">{{ fmtSize(row.size) }}</template></el-table-column>
        <el-table-column prop="deleted_time" label="删除时间" width="160" />
        <el-table-column label="剩余" width="90"><template #default="{ row }">{{ row.days_left }} 天</template></el-table-column>
        <el-table-column label="操作" width="210">
          <template #default="{ row }">
            <el-button size="small" type="primary" text @click="preview(row)">预览</el-button>
            <el-button size="small" type="success" text @click="restore(row)">恢复</el-button>
            <el-button size="small" type="danger" text @click="purge(row)">彻底删除</el-button>
          </template>
        </el-table-column>
      </el-table>
      <el-empty v-if="!items.length" description="回收站是空的" />
    </div>
    <el-dialog v-model="prevDlg.open" :title="'预览：' + prevDlg.name" width="720px" @close="closePrev" destroy-on-close>
      <video v-if="prevDlg.id" controls autoplay
             :src="'/api/recycle/file?id=' + encodeURIComponent(prevDlg.id)"
             style="width:100%;border-radius:10px;background:#000;max-height:60vh" />
    </el-dialog>
  </div>`,
};

/* ---------------- 系统设置 ---------------- */
const SettingsView = {
  setup() {
    const cfg = reactive({ system_name: '', save_dir: '', nas_label: '', backfill_days: 3,
                           notify_web: true, notify_desktop: false, notify_webhook: '',
                           battery_warn_enabled: true, battery_warn_threshold: 20,
                           auto_transcode: true, transcode_mode: 'auto',
                           transcode_workers: 2, transcode_cpu_threads: 2,
                           ai_backend: 'auto', ai_workers: 2, ai_cpu_threads: 2,
                           cpu_load_limit: 80 });
    const info = ref(null);
    const mi = ref(null);
    const saving = ref(false);
    const pw = reactive({ old: '', new: '' });
    async function load() {
      try {
        const d = await api('/api/settings');
        Object.assign(cfg, d.config);
        if (cfg.transcode_mode === 'software') cfg.transcode_mode = 'cpu';
        info.value = { ...d.config, version: d.version, encoder: d.encoder,
                       transcode: d.transcode, engine: d.engine, gpu: d.gpu };
        mi.value = d.mi;
      } catch (e) { ElMessage.error(e.message); }
    }
    function applyN5105Preset() {
      cfg.transcode_mode = 'gpu';
      cfg.transcode_workers = 1;
      cfg.transcode_cpu_threads = 2;
      cfg.ai_backend = 'auto';
      cfg.ai_workers = 2;
      cfg.ai_cpu_threads = 2;
      cfg.cpu_load_limit = 75;
      ElMessage.info('已填入 N5105 推荐配置，请点击「保存设置」生效（Intel VAAPI/QSV 需映射 /dev/dri）');
    }
    async function save() {
      saving.value = true;
      try {
        if (cfg.notify_desktop) {
          const ok = await askDesktopNotify();
          if (!ok) {
            cfg.notify_desktop = false;
            ElMessage.warning('浏览器未授权桌面通知，已保持关闭；可在浏览器站点权限中开启');
          }
        }
        const d = await api('/api/settings', { method: 'POST', body: cfg });
        ElMessage.success('设置已保存');
        store.system_name = d.config.system_name;
        store.notify_desktop = !!d.config.notify_desktop;
      } catch (e) { ElMessage.error(e.message); }
      finally { saving.value = false; }
    }
    async function changePw() {
      try {
        await api('/api/auth/password', { method: 'POST', body: pw });
        ElMessage.success('密码已修改');
        pw.old = pw.new = '';
      } catch (e) { ElMessage.error(e.message); }
    }
    const scanning = ref(false);
    const transcoding = ref(false);
    async function transcodeAll() {
      try {
        await ElMessageBox.confirm(
          '将把所有非 H.264 录像后台转为浏览器可直接播放的 MP4（原子替换原文件）。继续吗？',
          '批量转码历史录像', { type: 'info' });
      } catch (e) { return; }
      transcoding.value = true;
      try {
        const r = await api('/api/videos/transcode-all', { method: 'POST' });
        ElMessage.success(r.message || '批量转码任务已开始');
      } catch (e) { ElMessage.error(e.message); }
      finally { transcoding.value = false; }
    }
    async function scanCorrupt() {
      try {
        await ElMessageBox.confirm(
          '将全量解码校验所有录像：损坏的会自动从小米云重新下载（最多 2 次），重下仍损坏的移入回收站（可恢复）。继续吗？',
          '扫描修复损坏录像', { type: 'warning' });
      } catch (e) { return; }
      scanning.value = true;
      try {
        const r = await api('/api/videos/scan-corrupt', { method: 'POST' });
        ElMessage.success(r.message || '扫描任务已开始');
      } catch (e) { ElMessage.error(e.message); }
      finally { scanning.value = false; }
    }
    onMounted(load);
    return { cfg, info, mi, saving, pw, save, changePw, store, scanning, scanCorrupt,
             transcoding, transcodeAll, applyN5105Preset };
  },
  template: `
  <div>
    <div class="page-head">
      <div><div class="title">系统设置</div><div class="desc">系统信息、存储目录、通知与安全设置</div></div>
    </div>
    <gpu-alert-box :gpu="info && info.gpu" @refresh="load" />
    <div class="two-col">
      <div class="panel panel-pad">
        <div class="panel-title"><span class="bar"></span>基础配置</div>
        <el-form label-position="top">
          <el-form-item label="系统名称">
            <el-input v-model="cfg.system_name" />
          </el-form-item>
          <el-form-item label="录像保存目录（NAS 挂载路径）">
            <el-input v-model="cfg.save_dir" placeholder="例如 /mnt/nas/SmartLock" />
          </el-form-item>
          <el-form-item label="存储名称">
            <el-input v-model="cfg.nas_label" placeholder="飞牛 NAS" />
          </el-form-item>
          <el-form-item label="默认回溯天数">
            <el-input-number v-model="cfg.backfill_days" :min="1" :max="30" />
          </el-form-item>
          <el-form-item label="通知">
            <el-switch v-model="cfg.notify_web" active-text="站内通知" style="margin-right:18px" />
            <el-switch v-model="cfg.notify_desktop" active-text="浏览器桌面通知" />
          </el-form-item>
          <el-form-item label="低电量提醒">
            <el-switch v-model="cfg.battery_warn_enabled" active-text="开启" style="margin-right:16px" />
            <span style="color:#9aa8c0;font-size:13px">低于</span>
            <el-input-number v-model="cfg.battery_warn_threshold" :min="1" :max="100"
                             :disabled="!cfg.battery_warn_enabled" size="small" style="margin:0 8px" />
            <span style="color:#9aa8c0;font-size:13px">% 时发送通知</span>
          </el-form-item>
          <el-form-item label="Webhook 通知地址（可选）">
            <el-input v-model="cfg.notify_webhook" placeholder="企业微信 / 钉钉 / 飞书机器人地址" />
          </el-form-item>
          <el-button type="primary" :loading="saving" @click="save">保存设置</el-button>
        </el-form>
      </div>

      <div style="display:flex;flex-direction:column;gap:16px">
        <div class="panel panel-pad">
          <div class="panel-title"><span class="bar"></span>账号安全</div>
          <el-form label-position="top">
            <el-form-item label="当前密码"><el-input v-model="pw.old" type="password" show-password /></el-form-item>
            <el-form-item label="新密码（至少 4 位）"><el-input v-model="pw.new" type="password" show-password /></el-form-item>
            <el-button @click="changePw">修改访问密码</el-button>
          </el-form>
        </div>

        <div class="panel panel-pad">
          <div class="panel-title"><span class="bar"></span>转码设置</div>
          <el-form label-position="top">
            <el-form-item label="新录像保存后自动转码">
              <el-switch v-model="cfg.auto_transcode" active-text="开启" inactive-text="关闭" />
              <div style="color:#9aa8c0;font-size:12px;line-height:1.5">
                开启后新录像在后台转为 H.264 MP4 并替换原文件，打开即播；关闭则保持原始文件，仅播放时按需转码。
              </div>
            </el-form-item>
            <el-form-item label="编码方式">
              <el-radio-group v-model="cfg.transcode_mode">
                <el-radio-button value="auto">自动（优先 GPU）</el-radio-button>
                <el-radio-button value="gpu">仅 GPU 硬件</el-radio-button>
                <el-radio-button value="cpu">仅 CPU 软件</el-radio-button>
              </el-radio-group>
              <div style="color:#9aa8c0;font-size:12px;margin-top:4px">
                当前生效：<b>{{ info && info.engine && info.engine.transcode ? info.engine.transcode.encoder : (info && info.encoder || '—') }}</b>
                （{{ info && info.engine && info.engine.transcode ? info.engine.transcode.device.toUpperCase() : 'CPU' }} · Intel 核显：VAAPI 优先、QSV 兜底，实测通过才启用）
              </div>
            </el-form-item>
            <el-form-item label="转码并行数">
              <el-input-number v-model="cfg.transcode_workers" :min="1" :max="8" size="small" />
              <span style="color:#9aa8c0;font-size:12px;margin-left:10px">同时转码的录像数</span>
            </el-form-item>
            <el-form-item label="转码 CPU 线程">
              <el-input-number v-model="cfg.transcode_cpu_threads" :min="1" :max="16" size="small" />
              <span style="color:#9aa8c0;font-size:12px;margin-left:10px">单个 ffmpeg 任务的线程数</span>
            </el-form-item>
            <el-form-item label="历史录像转换">
              <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
                <el-button :loading="transcoding" @click="transcodeAll">转码全部历史录像</el-button>
                <span style="color:#9aa8c0;font-size:12px">
                  共 {{ info && info.transcode ? info.transcode.total : 0 }} 条，其中
                  <b>{{ info && info.transcode ? info.transcode.pending : 0 }}</b> 条需转换（已是 H.264 的会自动跳过）
                </span>
              </div>
            </el-form-item>
            <el-button type="primary" :loading="saving" @click="save">保存转码设置</el-button>
          </el-form>
        </div>

        <div class="panel panel-pad">
          <div class="panel-title"><span class="bar"></span>CPU / GPU 分工与 AI 并发</div>
          <el-form label-position="top">
            <el-form-item label="AI 推理后端">
              <el-radio-group v-model="cfg.ai_backend">
                <el-radio-button value="auto">自动探测</el-radio-button>
                <el-radio-button value="cpu">CPU 推理</el-radio-button>
                <el-radio-button value="gpu">Intel 核显优先（OpenCL）</el-radio-button>
                <el-radio-button value="openvino">OpenVINO GPU</el-radio-button>
              </el-radio-group>
              <div style="color:#9aa8c0;font-size:12px;margin-top:4px">
                当前生效：<b>{{ info && info.engine && info.engine.ai ? info.engine.ai.backend : '—' }}</b>
                <span v-if="info && info.engine && info.engine.ai && info.engine.ai.ov_info && info.engine.ai.ov_info.ov_version">
                  · OpenVINO {{ info.engine.ai.ov_info.ov_version.split('-')[0] }} · 交叉校验特征余弦 {{ info.engine.ai.ov_info.feat_cosine }}
                </span>
                <span v-if="info && info.engine && info.engine.ai && info.engine.ai.fallback" style="color:#ff9aab">（GPU 调用失败，已回退 CPU · 详见上方告警）</span>
                <span>· 自动探测优先 OpenVINO GPU（静态 shape + GPU/CPU 交叉校验），未通过时回退 OpenCL / CPU</span>
              </div>
            </el-form-item>
            <el-form-item label="AI 并行数">
              <el-input-number v-model="cfg.ai_workers" :min="1" :max="8" size="small" />
              <span style="color:#9aa8c0;font-size:12px;margin-left:10px">同时分析录像的线程数，队列积压时增加可加快处理</span>
            </el-form-item>
            <el-form-item label="AI CPU 线程">
              <el-input-number v-model="cfg.ai_cpu_threads" :min="1" :max="16" size="small" />
              <span style="color:#9aa8c0;font-size:12px;margin-left:10px">OpenCV 单任务线程数，避免与转码互抢 CPU</span>
            </el-form-item>
            <el-form-item label="CPU 动态限载">
              <el-input-number v-model="cfg.cpu_load_limit" :min="0" :max="100" size="small" />
              <span style="color:#9aa8c0;font-size:12px;margin-left:10px">负载超过该百分比时暂停派发新任务，0 表示不限载</span>
              <div v-if="info && info.engine" style="color:#9aa8c0;font-size:12px;margin-top:4px">
                /dev/dri：{{ info.engine.transcode.devices && info.engine.transcode.devices.has_render_node ? '已映射' : '未映射（VAAPI / QSV 不可用）' }}
                · AI 实测后端：{{ info.engine.ai.backend }}（{{ info.engine.ai.probe_ms || '—' }} ms）
                <span v-if="info.engine.ai.gpu_device"> · {{ info.engine.ai.gpu_device }}</span>
              </div>
            </el-form-item>
            <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:12px">
              <el-button @click="applyN5105Preset">应用 N5105 推荐配置</el-button>
              <span style="color:#9aa8c0;font-size:12px">核显 VAAPI/QSV 转码 + AI 自动选核显/CPU + 75% 动态限载，GPU / CPU 并行不互抢</span>
            </div>
            <el-button type="primary" :loading="saving" @click="save">保存性能设置</el-button>
          </el-form>
        </div>

        <div class="panel panel-pad">
          <div class="panel-title"><span class="bar"></span>数据维护</div>
          <div style="display:flex;align-items:center;gap:12px">
            <el-button :loading="scanning" @click="scanCorrupt">扫描修复损坏录像</el-button>
            <span style="color:#6b7994;font-size:12px">解码校验全部录像，损坏的自动重新下载，无效的移入回收站</span>
          </div>
        </div>

        <div class="panel panel-pad">
          <div class="panel-title"><span class="bar"></span>系统信息</div>
          <div class="kv-list" v-if="info">
            <div class="row"><span class="k">系统版本</span><span class="v">{{ info.version || store.version }}</span></div>
            <div class="row"><span class="k">转码编码器</span><span class="v">{{ info.engine && info.engine.transcode ? info.engine.transcode.encoder : (info.encoder || '—') }}（{{ info.engine && info.engine.transcode ? info.engine.transcode.device.toUpperCase() : 'CPU' }}）</span></div>
            <div class="row"><span class="k">AI 推理后端</span><span class="v">{{ info.engine && info.engine.ai ? info.engine.ai.backend : '—' }}（并发 {{ info.engine && info.engine.ai ? info.engine.ai.workers : '—' }}）</span></div>
            <div class="row"><span class="k">指纹设备</span><span class="v">{{ info.did || '未绑定' }}</span></div>
            <div class="row"><span class="k">设备型号</span><span class="v">{{ info.model || '未设置' }}</span></div>
            <div class="row"><span class="k">小米账号</span><span class="v">{{ mi && mi.logged_in ? mi.username + '（已登录）' : '未登录' }}</span></div>
            <div class="row"><span class="k">运行环境</span><span class="v">FastAPI · Python</span></div>
          </div>
          <p style="color:#6b7994;font-size:12px;margin-top:12px">
            小米账号登录请前往 <a href="#/cloud" style="color:#8fb0ff">云端录像</a> 页面。
          </p>
        </div>
      </div>
    </div>
  </div>`,
};

/* ---------------- 运行日志 ---------------- */
const LogsView = {
  setup() {
    const log = ref([]);
    const tasks = ref([]);
    const ops = ref([]);
    const tab = ref('run');
    let timer = null;
    async function load() {
      try { const d = await api('/api/logs'); log.value = d.log; tasks.value = d.tasks; ops.value = d.op_log; }
      catch (e) { /* ignore */ }
    }
    onMounted(() => { load(); timer = setInterval(load, 3000); });
    onUnmounted(() => clearInterval(timer));
    function isErr(l) { return /失败|error|异常|traceback/i.test(l); }
    return { log, tasks, ops, tab, isErr };
  },
  template: `
  <div>
    <div class="page-head">
      <div><div class="title">运行日志</div><div class="desc">服务运行状态、任务与操作审计</div></div>
    </div>
    <div class="panel panel-pad">
      <el-tabs v-model="tab">
        <el-tab-pane label="运行日志" name="run">
          <div class="log-box">
            <div v-for="(l, i) in log" :key="i" :class="{ 'ln-err': isErr(l) }">{{ l }}</div>
            <div v-if="!log.length" style="color:#6b7994">暂无日志</div>
          </div>
        </el-tab-pane>
        <el-tab-pane label="任务" name="tasks">
          <el-table :data="tasks" style="width:100%">
            <el-table-column prop="name" label="任务" min-width="200" />
            <el-table-column label="状态" width="240">
              <template #default="{ row }">
                <span :style="{ color: row.status.includes('失败') ? '#ff9aab' : (row.status === '完成' ? '#6ee7c2' : '#ffcf8a') }">{{ row.status }}</span>
              </template>
            </el-table-column>
          </el-table>
          <el-empty v-if="!tasks.length" description="暂无任务" />
        </el-tab-pane>
        <el-tab-pane label="操作日志" name="ops">
          <el-table :data="ops" style="width:100%">
            <el-table-column prop="time" label="时间" width="180" />
            <el-table-column prop="action" label="操作" width="140" />
            <el-table-column prop="detail" label="详情" show-overflow-tooltip />
            <el-table-column prop="ip" label="IP" width="150" />
          </el-table>
          <el-empty v-if="!ops.length" description="暂无操作记录" />
        </el-tab-pane>
      </el-tabs>
    </div>
  </div>`,
};

/* ---------------- 任务进度 ---------------- */
/* GPU 异常提醒与诊断明细（任务进度 / 系统设置 / AI 页共用） */
const GpuAlertBox = {
  props: { gpu: { type: Object, default: null }, compact: { type: Boolean, default: false } },
  emits: ['refresh'],
  setup(props, { emit }) {
    const busy = ref(false);
    const showChecks = ref(false);
    const issues = computed(() => (props.gpu && props.gpu.issues) || []);
    const checks = computed(() => (props.gpu && props.gpu.checks) || []);
    async function redetect() {
      busy.value = true;
      try {
        const d = await api('/api/gpu/diagnostics?refresh=1');
        if (d.issues && d.issues.length) {
          ElMessage.warning('GPU 检测完成，仍有 ' + d.issues.length + ' 项异常，详见下方原因');
        } else {
          ElMessage.success('GPU 检测完成，当前无异常');
        }
        emit('refresh', d);
      } catch (e) { ElMessage.error(e.message); }
      finally { busy.value = false; }
    }
    async function clear() {
      try {
        await api('/api/gpu/alerts/clear', { method: 'POST', body: {} });
        ElMessage.success('已清除 GPU 告警记录');
        emit('refresh');
      } catch (e) { ElMessage.error(e.message); }
    }
    const statusColor = { ok: '#6ee7c2', warn: '#ffcf8a', error: '#ff9aab' };
    const statusText = { ok: '正常', warn: '警告', error: '失败' };
    return { busy, showChecks, issues, checks, redetect, clear, statusColor, statusText };
  },
  template: `
  <div v-if="issues.length || (!compact && checks.length)" style="margin-bottom:16px">
    <div v-if="issues.length" style="border:1px solid rgba(255,154,171,.45);background:rgba(255,154,171,.10);border-radius:10px;padding:12px 14px">
      <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:8px">
        <span style="color:#ff9aab;font-weight:600;font-size:14px">
          <el-icon><WarningFilled /></el-icon> GPU 调用异常（{{ issues.length }}）
        </span>
        <span style="color:var(--text-3);font-size:12px">问题原因已同步推送到「消息通知」与容器日志</span>
        <span style="margin-left:auto;display:flex;gap:8px">
          <el-button size="small" type="warning" plain :loading="busy" @click="redetect">重新检测 GPU</el-button>
          <el-button size="small" plain @click="clear">清除告警</el-button>
        </span>
      </div>
      <div v-for="x in issues" :key="x.code" style="border-top:1px solid rgba(255,154,171,.2);padding:8px 0;font-size:12px;line-height:1.7">
        <div>
          <span :style="{color: x.level === 'error' ? '#ff9aab' : '#ffcf8a', fontWeight: 600}">{{ x.title }}</span>
          <span style="color:var(--text-3);margin-left:8px">{{ x.source === 'ai' ? 'AI 推理' : '视频转码' }} · {{ x.time }} · 发生 {{ x.count || 1 }} 次</span>
        </div>
        <div style="color:var(--text-2)">原因：{{ x.reason }}</div>
        <div v-if="x.detail" style="color:#ffb3c0;word-break:break-all">详情：{{ x.detail }}</div>
        <div v-if="x.hint" style="color:#9aa8c0">建议：{{ x.hint }}</div>
      </div>
    </div>
    <details v-if="!compact && checks.length" :open="issues.length > 0" style="margin-top:8px">
      <summary style="cursor:pointer;color:var(--text-3);font-size:12px;padding:4px 0">查看 GPU / 编码器检测明细（{{ checks.length }} 项）</summary>
      <div style="border:1px solid var(--border);border-radius:10px;padding:8px 12px;margin-top:6px">
        <div v-for="(c,i) in checks" :key="i" style="font-size:12px;line-height:1.7;padding:4px 0;border-top:1px solid var(--border)">
          <span :style="{color: statusColor[c.status] || '#8b98ad', fontWeight: 600}">[{{ statusText[c.status] || c.status }}]</span>
          <span style="color:var(--text-2);margin:0 8px">{{ (c.source === 'ai' ? 'AI' : c.source === 'device' ? '设备' : '转码') + ' · ' + c.name }}</span>
          <span style="color:var(--text-3)">{{ c.detail }}</span>
          <span v-if="c.hint" style="color:#9aa8c0"> · {{ c.hint }}</span>
        </div>
      </div>
    </details>
  </div>`,
};

const ProgressView = {
  setup() {
    const data = ref(null);
    const loading = ref(true);
    let timer = null;
    async function load() {
      try { data.value = await api('/api/progress'); }
      catch (e) { /* ignore */ }
      finally { loading.value = false; }
    }
    onMounted(() => { load(); timer = setInterval(load, 2500); });
    onUnmounted(() => clearInterval(timer));
    async function clearDone(kind) {
      try {
        await api('/api/progress/clear', { method: 'POST', body: kind ? { kind } : {} });
        ElMessage.success('已清理完成记录');
        load();
      } catch (e) { ElMessage.error(e.message); }
    }
    async function control(kind, action, rel) {
      try {
        await api('/api/progress/control', { method: 'POST', body: { kind, action, rel } });
        ElMessage.success({ pause: '已暂停', resume: '已继续',
                            cancel_queued: '已取消排队任务', cancel_one: '已取消' }[action] || '已操作');
        load();
      } catch (e) { ElMessage.error(e.message); }
    }
    async function retryFailed() {
      try {
        const r = await api('/api/ai/retry_failed', { method: 'POST', body: {} });
        ElMessage.success(r.queued ? ('已重新排队 ' + r.queued + ' 个失败录像') : '没有失败的录像需要重试');
        load();
      } catch (e) { ElMessage.error(e.message); }
    }
    function fmtDur(sec) {
      if (sec === undefined || sec === null) return '—';
      if (sec < 60) return sec + ' 秒';
      return Math.floor(sec / 60) + ' 分 ' + (sec % 60 ? (sec % 60) + ' 秒' : '');
    }
    function fmtWait(ts) {
      if (!ts) return '—';
      const d = Math.max(0, Math.floor(Date.now() / 1000 - ts));
      return d < 60 ? d + ' 秒' : Math.floor(d / 60) + ' 分 ' + (d % 60) + ' 秒';
    }
    function pctOf(r) { return Math.min(99, Math.max(1, Number(r.progress) || 0)); }
    const statusColor = { done: '#6ee7c2', skipped: '#8b98ad', degraded: '#ffcf8a', failed: '#ff9aab' };
    const statusText = { done: '已完成', skipped: '已跳过', degraded: '降级完成', failed: '失败' };
    const panels = computed(() => {
      const d = data.value || {};
      return [
        { key: 'transcode', title: '转码进度', desc: '下载后自动转码 · 历史批量转码',
          info: d.engine && d.engine.transcode, data: d.transcode || {} },
        { key: 'ai', title: 'AI 分析进度', desc: '抽帧 · 人脸检测 · 人员匹配',
          info: d.engine && d.engine.ai, data: d.ai || {} },
      ];
    });
    return { data, panels, loading, load, clearDone, control, retryFailed, fmtDur, fmtWait, pctOf,
             statusColor, statusText };
  },
  template: `
  <div v-loading="loading" class="page">
    <div class="page-head">
      <div>
        <div class="title">任务进度</div>
        <div class="desc">转码与 AI 识别队列实时监控 · 进行中 / 排队中 / 已完成</div>
      </div>
      <div class="tools">
        <span v-if="data && data.devices" style="color:var(--text-3);font-size:12px;margin-right:8px">
          CPU 负载 {{ data.devices.cpu_load_pct }}% / 上限 {{ data.devices.cpu_load_limit || '不限' }}%
          · /dev/dri {{ data.devices.has_render_node ? data.devices.dri_nodes.join(', ') : '未映射' }}
          <span v-if="data.devices.opencl_device"> · {{ data.devices.opencl_device }}</span>
        </span>
        <el-button @click="load"><el-icon><Refresh /></el-icon>刷新</el-button>
        <el-button @click="clearDone()">清理已完成记录</el-button>
      </div>
    </div>

    <gpu-alert-box :gpu="data && data.gpu" @refresh="load" />

    <div v-for="p in panels" :key="p.key" class="panel panel-pad" style="margin-bottom:16px">
      <div class="panel-title" style="flex-wrap:wrap;gap:8px">
        <span class="bar"></span>{{ p.title }}
        <span style="color:var(--text-3);font-size:12px;font-weight:400">{{ p.desc }}</span>
        <span style="margin-left:auto;display:flex;align-items:center;gap:8px">
          <span v-if="p.info" style="color:var(--text-3);font-size:12px;font-weight:400">
            {{ (p.info.device || 'cpu').toUpperCase() }} · {{ p.info.encoder || p.info.backend || '—' }}
            · 并发 {{ p.info.workers }} · CPU 线程 {{ p.info.cpu_threads }}
            <span v-if="p.info.fallback" style="color:#ff9aab">（GPU 调用失败，已回退 CPU · 原因见上方告警）</span>
          </span>
          <el-button size="small" type="warning" plain
                     @click="control(p.key, (data && data.paused && data.paused[p.key]) ? 'resume' : 'pause')">
            {{ data && data.paused && data.paused[p.key] ? '继续队列' : '暂停队列' }}
          </el-button>
          <el-button size="small" type="danger" plain @click="control(p.key, 'cancel_queued')">取消排队</el-button>
        </span>
      </div>

      <div style="display:flex;flex-wrap:wrap;gap:12px;margin-bottom:16px">
        <div style="flex:1;min-width:120px;background:rgba(122,167,255,.10);border-radius:10px;padding:10px 14px">
          <div style="color:var(--text-3);font-size:12px">进行中</div>
          <div style="font-size:22px;font-weight:600;color:#7aa7ff">{{ p.data.counts ? p.data.counts.running : 0 }}</div>
        </div>
        <div style="flex:1;min-width:120px;background:rgba(255,207,138,.10);border-radius:10px;padding:10px 14px">
          <div style="color:var(--text-3);font-size:12px">排队中</div>
          <div style="font-size:22px;font-weight:600;color:#ffcf8a">{{ p.data.counts ? p.data.counts.queued : 0 }}</div>
        </div>
        <div style="flex:1;min-width:120px;background:rgba(110,231,194,.10);border-radius:10px;padding:10px 14px">
          <div style="color:var(--text-3);font-size:12px">已完成</div>
          <div style="font-size:22px;font-weight:600;color:#6ee7c2">{{ p.data.counts ? p.data.counts.done : 0 }}</div>
        </div>
        <div style="flex:1;min-width:120px;background:rgba(255,154,171,.10);border-radius:10px;padding:10px 14px">
          <div style="color:var(--text-3);font-size:12px">失败</div>
          <div style="font-size:22px;font-weight:600;color:#ff9aab">{{ p.data.counts ? p.data.counts.failed : 0 }}</div>
          <el-button v-if="p.key === 'ai' && p.data.counts && p.data.counts.failed"
                     size="small" type="danger" text style="margin:-4px 0 0 -8px"
                     @click="retryFailed" title="把所有分析失败的录像重新入队">重试全部失败</el-button>
        </div>
        <div style="flex:1;min-width:140px;background:rgba(139,152,173,.10);border-radius:10px;padding:10px 14px">
          <div style="color:var(--text-3);font-size:12px">预计剩余 / 平均耗时</div>
          <div style="font-size:16px;font-weight:600;color:var(--text-1);margin-top:5px">
            {{ p.data.eta_seconds ? fmtDur(p.data.eta_seconds) : '—' }}
            <span style="font-size:11px;color:var(--text-3);font-weight:400"> / {{ p.data.avg_seconds ? fmtDur(p.data.avg_seconds) : '—' }}</span>
          </div>
        </div>
      </div>

      <div v-if="p.data.running && p.data.running.length" style="margin-bottom:16px">
        <div style="color:var(--text-2);font-size:13px;margin-bottom:8px">正在进行中（{{ p.data.running.length }}）</div>
        <div v-for="r in p.data.running" :key="'r-' + r.rel"
             style="border:1px solid var(--border);border-radius:10px;padding:10px 12px;margin-bottom:8px">
          <div style="display:flex;align-items:center;gap:8px;font-size:13px;margin-bottom:6px">
            <span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" :title="r.rel">{{ r.name }}</span>
            <span style="color:var(--text-3);font-size:12px">{{ r.stage }}</span>
            <span style="color:#7aa7ff;font-size:12px">{{ r.engine || '—' }}</span>
            <span style="color:var(--text-3);font-size:12px">已用 {{ fmtDur(r.elapsed || (r.started_at ? (Math.floor(Date.now()/1000) - r.started_at) : 0)) }}</span>
            <el-button size="small" type="danger" text @click="control(p.key, 'cancel_one', r.rel)">取消</el-button>
          </div>
          <el-progress :percentage="pctOf(r)" :stroke-width="6" :show-text="false" />
        </div>
      </div>

      <div v-if="p.data.queued && p.data.queued.length" style="margin-bottom:16px">
        <div style="color:var(--text-2);font-size:13px;margin-bottom:6px">排队等待（{{ p.data.queued.length }}）</div>
        <div style="max-height:160px;overflow-y:auto">
          <div v-for="r in p.data.queued.slice(0, 15)" :key="'q-' + r.rel"
               style="display:flex;gap:10px;padding:5px 2px;font-size:12px;color:var(--text-2)">
            <span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" :title="r.rel">{{ r.name }}</span>
            <span style="color:var(--text-3)">已等待 {{ fmtWait(r.queued_at) }}</span>
            <el-button size="small" type="danger" text @click="control(p.key, 'cancel_one', r.rel)">取消</el-button>
          </div>
        </div>
        <div v-if="p.data.queued.length > 15" style="color:var(--text-3);font-size:12px">
          其余 {{ p.data.queued.length - 15 }} 条省略…
        </div>
      </div>

      <div v-if="p.data.completed && p.data.completed.length">
        <div style="display:flex;align-items:center;gap:10px;margin-bottom:6px">
          <span style="color:var(--text-2);font-size:13px">已完成（最近 {{ Math.min(20, p.data.completed.length) }} 条）</span>
          <el-button size="small" text @click="clearDone(p.key)">清空</el-button>
        </div>
        <el-table :data="p.data.completed.slice(0, 20)" size="small" style="width:100%">
          <el-table-column prop="name" label="录像" min-width="200" show-overflow-tooltip />
          <el-table-column label="状态" width="96">
            <template #default="{ row }">
              <span :style="{ color: statusColor[row.status] || '#8b98ad' }">{{ statusText[row.status] || row.status }}</span>
            </template>
          </el-table-column>
          <el-table-column label="引擎" width="150">
            <template #default="{ row }">{{ row.engine || '—' }} <span style="color:var(--text-3)">{{ (row.device || '').toUpperCase() }}</span></template>
          </el-table-column>
          <el-table-column label="耗时" width="90">
            <template #default="{ row }">{{ fmtDur(row.elapsed) }}</template>
          </el-table-column>
          <el-table-column prop="detail" label="说明" min-width="180" show-overflow-tooltip />
        </el-table>
      </div>
      <el-empty v-else-if="!(p.data.running && p.data.running.length) && !(p.data.queued && p.data.queued.length)"
                description="暂无任务记录" :image-size="60" />
    </div>
  </div>`
};

/* ---------------- AI 识别 ---------------- */
const AiView = {
  setup() {
    const st = ref(null);
    const loading = ref(true);
    const persons = ref([]);
    const pending = ref([]);
    const reviews = ref([]);
    const allPersons = ref([]);
    const videos = ref([]);
    const videoCat = ref('all');
    const videoPage = ref(1);
    const videosTotal = ref(0);
    const allTotal = ref(0);
    const personQuery = ref('');
    const PAGE_SIZE = 60;
    const cfg = reactive({ ai_match_threshold: 0.363, ai_recycle_empty: false, ai_auto_analyze: false,
                           ai_backend: 'auto', ai_workers: 2, ai_cpu_threads: 2, cpu_load_limit: 80,
                           ai_sample_fps: 3, ai_max_frames: 300 });
    const analyzing = ref(false);
    const detailDlg = reactive({ open: false, person: null, samples: [], videos: [] });
    const previewRel = ref('');
    const videoDlg = reactive({ open: false, rel: '', item: null, persons: [] });
    const TABS = [
      { k: 'overview', label: '总览', icon: 'Odometer' },
      { k: 'persons', label: '人员库', icon: 'User' },
      { k: 'reviews', label: '待确认面孔', icon: 'QuestionFilled' },
      { k: 'results', label: '识别结果', icon: 'VideoCamera' },
      { k: 'settings', label: '设置', icon: 'Setting' },
    ];
    const tab = ref('overview');
    const pvHover = ref(0);
    const pvCache = reactive({});
    async function personHover(p) {
      pvHover.value = p.id;
      if (!pvCache[p.id]) {
        try { pvCache[p.id] = (await api('/api/ai/person-videos?person_id=' + p.id)).items || []; }
        catch (e) { pvCache[p.id] = []; }
      }
    }
    function personLeave() { pvHover.value = 0; }
    function goTab(k) {
      tab.value = k;
      if (parseHash().startsWith('/ai')) location.hash = '/ai/' + k;
    }
    const catLabels = { EMPTY: '无人', KNOWN: '已知人员', UNKNOWN: '未知人员', MULTIPLE: '多人',
                        UNCERTAIN: '无法确定', ERROR: '分析失败', QUEUED: '排队中' };
    const catColors = { EMPTY: '#6b7994', KNOWN: '#6ee7c2', UNKNOWN: '#ffcf8a', MULTIPLE: '#7aa7ff',
                        UNCERTAIN: '#c79bff', ERROR: '#ff9aab', QUEUED: '#8b98ad' };

    async function load() {
      loading.value = true;
      try {
        st.value = await api('/api/ai/status');
        Object.assign(cfg, st.value.config || {});
        persons.value = (await api('/api/ai/persons?status=known')).items;
        pending.value = (await api('/api/ai/persons?status=pending')).items;
        await loadReviews();
        videoPage.value = 1;
        await loadVideos();
        try { allTotal.value = (await api('/api/ai/videos?category=all&page_size=1')).total || 0; } catch (e) {}
      } catch (e) { ElMessage.error(e.message); }
      finally { loading.value = false; }
    }
    async function loadVideos() {
      const d = await api('/api/ai/videos?category=' + videoCat.value
        + '&page=' + videoPage.value + '&page_size=' + PAGE_SIZE);
      videos.value = d.items;
      videosTotal.value = d.total || 0;
      if (videoCat.value === 'all') allTotal.value = videosTotal.value;
    }
    async function loadReviews() {
      try {
        const d = await api('/api/ai/reviews?status=pending');
        reviews.value = (d.items || []).map(r => ({ ...r, _choice: '', _name: '' }));
      } catch (e) { reviews.value = []; }
      try {  // 人员库全量列表：候选只是 top 命中，库里其他人也要能选
        const kn = (await api('/api/ai/persons?status=known')).items;
        const pd = (await api('/api/ai/persons?status=pending')).items;
        allPersons.value = [...(kn || []), ...(pd || [])];
      } catch (e) { allPersons.value = []; }
    }
    async function resolveReview(r, action) {
      try {
        if (action === 'confirm') {
          if (!r._choice) { ElMessage.warning('请先选择归属人员'); return; }
          const body = { id: r.id, action: 'confirm' };
          if (r._choice === '__new__') {
            if (!(r._name || '').trim()) { ElMessage.warning('请填写新人员名称'); return; }
            body.name = r._name.trim();
          } else body.pid = Number(r._choice);
          await api('/api/ai/reviews/resolve', { method: 'POST', body });
          ElMessage.success('已确认归属');
        } else {
          await api('/api/ai/reviews/resolve', { method: 'POST', body: { id: r.id, action: 'dismiss' } });
          ElMessage.success('已忽略，该面孔不会进入人员库');
        }
        await loadReviews();
        persons.value = (await api('/api/ai/persons?status=known')).items;
      } catch (e) { ElMessage.error(e.message); }
    }
    function fmtTs(s) {
      s = Math.max(0, Math.round(s || 0));
      return Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0');
    }
    async function downloadModels() {
      await api('/api/ai/models/download', { method: 'POST' });
      ElMessage.success('模型下载任务已开始');
      poll();
    }
    let timer = null;
    function poll() {
      clearInterval(timer);
      timer = setInterval(async () => {
        if (!st.value || (!st.value.downloading && !st.value.queue && !analyzing.value)) { clearInterval(timer); await load(); return; }
        try { st.value = await api('/api/ai/status'); } catch (e) {}
      }, 3000);
    }
    async function analyzeAll() {
      analyzing.value = true;
      try {
        const r = await api('/api/ai/analyze', { method: 'POST', body: {} });
        ElMessage.success(`已加入 ${r.queued} 条分析任务`);
        poll();
      } catch (e) { ElMessage.error(e.message); }
      finally { analyzing.value = false; }
    }
    async function reanalyzeAll() {
      try {
        await ElMessageBox.confirm(
          '全部录像重新分析（含已分析的）？识别结果会按当前人员库重建，' +
          '视频较多时需要较长时间。', '全部重新分析', { type: 'warning' });
      } catch (e) { return; }
      analyzing.value = true;
      try {
        const r = await api('/api/ai/analyze', { method: 'POST', body: { all: true } });
        ElMessage.success(`已加入 ${r.queued} 条分析任务`);
        poll();
      } catch (e) { ElMessage.error(e.message); }
      finally { analyzing.value = false; }
    }
    async function analyzeOne(rel) {
      await api('/api/ai/analyze', { method: 'POST', body: { rels: [rel] } });
      ElMessage.success('已加入分析队列');
      poll();
    }
    async function reanalyze(v) {
      try {
        await ElMessageBox.confirm(
          '按当前人员库重新分析该录像？识别结果与人员关联会以本次人员库为准重建。',
          '重新分析', { type: 'warning' });
      } catch (e) { return; }
      await analyzeOne(v.rel);
    }
    async function saveCfg() {
      await api('/api/ai/config', { method: 'POST', body: { ...cfg } });
      ElMessage.success('已保存');
    }
    async function unlinkVideo(v) {
      try {
        await ElMessageBox.confirm(
          `取消「${detailDlg.person.name}」与这条录像的关联？（样本不受影响）`,
          '取消关联', { type: 'warning' });
      } catch (e) { return; }
      try {
        await api('/api/ai/unlink', { method: 'POST',
          body: { person_id: detailDlg.person.id, video_rel: v.rel } });
        ElMessage.success('已取消关联');
        detailDlg.videos = (await api('/api/ai/person-videos?person_id=' + detailDlg.person.id)).items;
        persons.value = (await api('/api/ai/persons?status=known')).items;
        pending.value = (await api('/api/ai/persons?status=pending')).items;
      } catch (e) { ElMessage.error(e.message); }
    }
    async function openPerson(p) {
      detailDlg.person = p;
      detailDlg.samples = (await api('/api/ai/samples?person_id=' + p.id)).items;
      detailDlg.videos = (await api('/api/ai/person-videos?person_id=' + p.id)).items;
      previewRel.value = '';
      detailDlg.open = true;
    }
    async function renamePerson(p) {
      try {
        const { value } = await ElMessageBox.prompt('人员名称（与已有人员同名会自动合并）', '确认人员', { inputValue: p.name });
        const r = await api('/api/ai/persons/update', { method: 'POST', body: { id: p.id, name: value, status: p.status === 'pending' ? 'known' : p.status } });
        if (r.merged_into) ElMessage.success(`已自动合并到同名人员「${r.name}」`);
        else if (r.merge_skipped) ElMessage.warning(`已命名为「${r.name}」，但人脸特征与已有同名人员差异过大，未自动合并`);
        else ElMessage.success('已更新');
        detailDlg.open = false;
        load();
        if (videoDlg.open) await refreshVideoDlg();
      } catch (e) { if (e !== 'cancel') ElMessage.error(e.message || '操作失败'); }
    }
    async function ignorePerson(p) {
      await api('/api/ai/persons/update', { method: 'POST', body: { id: p.id, status: 'ignored' } });
      ElMessage.success('已忽略');
      load();
      if (videoDlg.open) await refreshVideoDlg();
    }
    async function mergePerson(p) {
      try {
        const list = persons.value.filter(x => x.id !== p.id);
        if (!list.length) { ElMessage.warning('没有可合并的已知人员'); return; }
        const { value } = await ElMessageBox.prompt(
          '合并到已有人员，输入其 ID：\n' + list.slice(0, 10).map(x => `${x.id} = ${x.name}`).join('\n'),
          '合并人员', { inputPattern: /^\d+$/ });
        await api('/api/ai/persons/merge', { method: 'POST', body: { src: p.id, dst: Number(value) } });
        ElMessage.success('已合并');
        detailDlg.open = false;
        load();
        if (videoDlg.open) await refreshVideoDlg();
      } catch (e) { if (e !== 'cancel') ElMessage.error(e.message || '操作失败'); }
    }
    async function mergeSameNames() {
      try {
        await ElMessageBox.confirm('将把名称相同的已确认人员自动合并（人脸特征差异过大的会跳过）。继续吗？', '合并同名人员', { type: 'warning' });
        const r = await api('/api/ai/persons/merge-duplicates', { method: 'POST' });
        if (r.merged.length) ElMessage.success(`已合并 ${r.merged.length} 人` + (r.skipped.length ? `，跳过 ${r.skipped.length} 人（特征差异大）` : ''));
        else ElMessage.info('没有可合并的同名人员');
        load();
      } catch (e) { if (e !== 'cancel') ElMessage.error(e.message || '操作失败'); }
    }
    async function delSample(s) {
      await api('/api/ai/samples/delete', { method: 'POST', body: { id: s.id } });
      ElMessage.success('样本已删除');
      if (detailDlg.person) detailDlg.samples = (await api('/api/ai/samples?person_id=' + detailDlg.person.id)).items;
      if (videoDlg.open && videoDlg.rel) await refreshVideoDlg();
    }
    async function openVideoDetail(v) {
      videoDlg.item = v;
      videoDlg.rel = v.rel;
      videoDlg.open = true;
      await refreshVideoDlg();
    }
    async function refreshVideoDlg() {
      videoDlg.persons = (await api('/api/ai/video-detail?rel=' + encodeURIComponent(videoDlg.rel))).items;
    }
    function filterCat(c) {
      videoCat.value = c;
      videoPage.value = 1;
      goTab('results');
      loadVideos();
    }
    const filteredPersons = computed(() => {
      const q = personQuery.value.trim().toLowerCase();
      if (!q) return persons.value;
      return persons.value.filter(p => (p.name || '').toLowerCase().includes(q));
    });
    function catCount(c) { return ((st.value || {}).stats || {}).videos?.[c] || 0; }
    const analyzedTotal = computed(() =>
      Object.values(((st.value || {}).stats || {}).videos || {}).reduce((a, b) => a + b, 0));
    const unanalyzedTotal = computed(() => Math.max(0, allTotal.value - analyzedTotal.value));
    const progressPct = computed(() =>
      allTotal.value ? Math.min(100, Math.round(analyzedTotal.value / allTotal.value * 100)) : 0);
    onMounted(() => {
      const m = (location.hash || '').match(/^#\/ai\/(\w+)/);
      if (m && TABS.some(t => t.k === m[1])) tab.value = m[1];
      load();
    });
    const SearchIcon = ElementPlusIconsVue.Search;
    return { st, loading, persons, pending, filteredPersons, personQuery, videos, videoCat, videoPage,
             videosTotal, allTotal, unanalyzedTotal, progressPct, PAGE_SIZE,
             cfg, analyzing, detailDlg, videoDlg, TABS, tab, goTab,
             catLabels, catColors, load, loadVideos, downloadModels, analyzeAll, analyzeOne, reanalyze, reanalyzeAll, 
             saveCfg, openPerson, renamePerson, ignorePerson, mergePerson, delSample,
             catCount, analyzedTotal, mergeSameNames, openVideoDetail, refreshVideoDlg, filterCat,
             openPlayer, previewRel, fmtSize, fmtDuration, SearchIcon, pvHover, pvCache, personHover, personLeave,
             reviews, allPersons, loadReviews, resolveReview, unlinkVideo, fmtTs };
  },
  template: `
  <div v-loading="loading" class="page">
    <div class="page-head">
      <div>
        <div class="title">AI 识别</div>
        <div class="desc">本地人脸识别 · 人员库自动匹配 · 无人画面自动分类</div>
      </div>
      <div class="tools">
        <el-button v-if="st && !st.ready" type="warning" plain :loading="st.downloading" @click="downloadModels">下载模型</el-button>
        <el-button type="primary" :loading="analyzing" :disabled="st && !st.ready" @click="analyzeAll">分析全部录像</el-button>
        <el-button :loading="analyzing" :disabled="st && !st.ready" @click="reanalyzeAll">全部重新分析</el-button>
        <el-button circle @click="load"><el-icon><Refresh /></el-icon></el-button>
      </div>
    </div>

    <gpu-alert-box :gpu="st && st.gpu" compact @refresh="load" />

    <template v-if="st">
      <div class="ai-tabs">
        <div v-for="t in TABS" :key="t.k" class="ai-tab" :class="{ active: tab === t.k }" @click="goTab(t.k)">
          <el-icon><component :is="t.icon" /></el-icon>{{ t.label }}
          <span v-if="t.k === 'persons' && pending.length" class="ai-tab-badge">{{ pending.length }}</span>
          <span v-else-if="t.k === 'reviews' && reviews.length" class="ai-tab-badge warn">{{ reviews.length }}</span>
          <span v-else-if="t.k === 'overview' && st.queue" class="ai-tab-badge warn">{{ st.queue }}</span>
        </div>
      </div>

      <el-alert v-if="st.error" :title="st.error" type="error" :closable="false" style="margin:14px 0" />

      <template v-if="tab === 'overview'">
        <div class="card ai-hero">
          <div class="hero-main">
            <div class="hero-label">识别进度</div>
            <div class="hero-num">{{ analyzedTotal }}<span class="of">/ {{ allTotal }}</span></div>
            <div class="hero-sub">条录像完成 AI 识别，覆盖全部门前录像</div>
            <el-progress :percentage="progressPct" :stroke-width="8" :show-text="false" class="hero-bar" />
            <div v-if="st.queue" class="hero-queue">⏳ 分析队列剩余 {{ st.queue }} 条，完成后自动刷新</div>
          </div>
          <div class="hero-side">
            <div class="ai-chip" :class="st.ready ? 'ok' : 'warn'" :title="st.ready ? (st.builtin ? '镜像内置模型，无需下载' : '模型已就绪') : '点击下载识别模型'"
                 @click="!st.ready && downloadModels()">
              <el-icon><MagicStick /></el-icon>{{ st.ready ? (st.builtin ? '识别引擎就绪 · 镜像内置' : '识别引擎就绪') : (st.downloading ? '模型下载中…' : '模型未就绪 · 点击下载') }}
            </div>
            <div class="ai-chip" :class="st.opencv ? 'ok' : 'err'">
              <el-icon><Cpu /></el-icon>OpenCV 推理引擎{{ st.opencv ? ' · 已安装' : ' · 未安装' }}
            </div>
            <div class="ai-chip info">
              <el-icon><User /></el-icon>人员库 {{ persons.length }} 人 · 待确认 {{ pending.length }} 人
            </div>
          </div>
        </div>

        <div class="stat-grid ai-stats8">
          <div class="stat clickable" title="查看全部识别结果" @click="filterCat('all')"><div class="top"><span>已分析</span><span class="ico"><el-icon><DataLine /></el-icon></span></div>
            <div class="num grad">{{ analyzedTotal }}</div><div class="sub">条完成识别</div></div>
          <div class="stat clickable" title="查看命中人员库的录像" @click="filterCat('KNOWN')"><div class="top"><span>已知人员</span><span class="ico" style="background:rgba(110,231,194,.14);color:#6ee7c2"><el-icon><User /></el-icon></span></div>
            <div class="num" style="color:#6ee7c2">{{ catCount('KNOWN') }}</div><div class="sub">命中人员库</div></div>
          <div class="stat clickable" title="查看含未知人员的录像" @click="filterCat('UNKNOWN')"><div class="top"><span>未知人员</span><span class="ico" style="background:rgba(255,207,138,.14);color:#ffcf8a"><el-icon><QuestionFilled /></el-icon></span></div>
            <div class="num" style="color:#ffcf8a">{{ catCount('UNKNOWN') }}</div><div class="sub">待人工确认</div></div>
          <div class="stat clickable" title="查看多人画面的录像" @click="filterCat('MULTIPLE')"><div class="top"><span>多人画面</span><span class="ico" style="background:rgba(122,167,255,.14);color:#7aa7ff"><el-icon><UserFilled /></el-icon></span></div>
            <div class="num" style="color:#7aa7ff">{{ catCount('MULTIPLE') }}</div><div class="sub">多人同时出现</div></div>
          <div class="stat clickable" title="查看无法确定的录像" @click="filterCat('UNCERTAIN')"><div class="top"><span>无法确定</span><span class="ico" style="background:rgba(199,155,255,.14);color:#c79bff"><el-icon><HelpFilled /></el-icon></span></div>
            <div class="num" style="color:#c79bff">{{ catCount('UNCERTAIN') }}</div><div class="sub">相似度不足</div></div>
          <div class="stat clickable" title="查看无人画面的录像" @click="filterCat('EMPTY')"><div class="top"><span>无人画面</span><span class="ico" style="background:rgba(107,121,148,.16);color:#8b98ad"><el-icon><VideoPause /></el-icon></span></div>
            <div class="num" style="color:#8b98ad">{{ catCount('EMPTY') }}</div><div class="sub">空镜头</div></div>
          <div class="stat clickable" title="查看分析失败的录像" @click="filterCat('ERROR')"><div class="top"><span>分析失败</span><span class="ico" style="background:rgba(255,154,171,.14);color:#ff9aab"><el-icon><WarningFilled /></el-icon></span></div>
            <div class="num" style="color:#ff9aab">{{ catCount('ERROR') }}</div><div class="sub">可重新分析</div></div>
          <div class="stat clickable" title="查看尚未分析的录像" @click="filterCat('none')"><div class="top"><span>未分析</span><span class="ico" style="background:rgba(139,152,173,.14);color:#a7b3c7"><el-icon><Clock /></el-icon></span></div>
            <div class="num" style="color:#a7b3c7">{{ unanalyzedTotal }}</div><div class="sub">等待识别</div></div>
        </div>

        <div class="card ai-pending" v-if="pending.length">
          <div class="card-title" style="display:flex;align-items:center;gap:8px">
            待确认人员
            <span class="ai-badge" style="color:#ffcf8a;border-color:rgba(255,207,138,.4)">{{ pending.length }}</span>
            <el-button link type="primary" size="small" style="margin-left:auto" @click="goTab('persons')">前往人员库 →</el-button>
          </div>
          <div class="ai-faces">
            <div v-for="p in pending" :key="p.id" class="ai-face">
              <div class="ava" @click="openPerson(p)">
                <img v-if="p.first_sample" :src="'/api/ai/snapshot?sample_id=' + p.first_sample" />
                <div v-else class="ph">无快照</div>
              </div>
              <div class="nm" :title="p.name">{{ p.name }}</div>
              <div class="sub">{{ p.samples }} 样本 · {{ p.videos }} 录像</div>
              <div class="ops">
                <el-button size="small" type="primary" @click="renamePerson(p)">确认</el-button>
                <el-button size="small" @click="ignorePerson(p)">忽略</el-button>
              </div>
            </div>
          </div>
        </div>

        <div class="card ai-pending" v-if="reviews.length">
          <div class="card-title" style="display:flex;align-items:center;gap:8px">
            待确认面孔
            <span class="ai-badge" style="color:#7aa7ff;border-color:rgba(122,167,255,.4)">{{ reviews.length }}</span>
            <span style="color:var(--text-3);font-size:12px;font-weight:400">多人画面中无法自动认定的面孔，需要你确认是谁</span>
            <el-button link type="primary" size="small" style="margin-left:auto" @click="goTab('reviews')">前往确认 →</el-button>
          </div>
          <div class="ai-faces">
            <div v-for="r in reviews.slice(0, 8)" :key="r.id" class="ai-face">
              <div class="ava">
                <img :src="'/api/ai/review-snapshot?id=' + r.id" />
              </div>
              <div class="nm" :title="r.video_rel">{{ r.video_rel.split('/').pop() }}</div>
              <div class="sub">{{ fmtTs(r.ts) }} 处出现</div>
            </div>
          </div>
        </div>
      </template>

      <template v-else-if="tab === 'persons'">
        <div class="card ai-pending" v-if="pending.length" style="margin-bottom:16px">
          <div class="card-title" style="display:flex;align-items:center;gap:8px">
            待确认人员
            <span class="ai-badge" style="color:#ffcf8a;border-color:rgba(255,207,138,.4)">{{ pending.length }}</span>
            <span style="color:var(--text-3);font-size:12px;font-weight:400;margin-left:auto">确认后进入人员库，用于后续自动匹配</span>
          </div>
          <div class="ai-faces">
            <div v-for="p in pending" :key="p.id" class="ai-face">
              <div class="ava" @click="openPerson(p)"
                   @mouseenter="personHover(p)" @mouseleave="personLeave"
                   :title="pvHover === p.id && pvCache[p.id] && pvCache[p.id].length ? '' : '悬停预览最近录像'">
                <video v-if="pvHover === p.id && pvCache[p.id] && pvCache[p.id].length"
                       :src="'/media/' + pvCache[p.id][0].rel" autoplay muted loop playsinline preload="none"></video>
                <img v-if="p.first_sample" :src="'/api/ai/snapshot?sample_id=' + p.first_sample" />
                <div v-else class="ph">无快照</div>
              </div>
              <div class="nm" :title="p.name">{{ p.name }}</div>
              <div class="sub">{{ p.samples }} 样本 · {{ p.videos }} 录像</div>
              <div class="ops">
                <el-button size="small" type="primary" @click="renamePerson(p)">确认</el-button>
                <el-button size="small" @click="ignorePerson(p)">忽略</el-button>
              </div>
            </div>
          </div>
        </div>

        <div class="card">
          <div class="card-title" style="display:flex;justify-content:space-between;align-items:center">
            <span>人员库 <span style="color:#8b98ad;font-size:14px">({{ persons.length }})</span></span>
            <div style="display:flex;gap:8px;align-items:center">
              <el-input v-model="personQuery" size="small" placeholder="搜索人员" clearable
                        style="width:150px" :prefix-icon="SearchIcon" />
              <el-button v-if="persons.length > 1" size="small" plain @click="mergeSameNames">合并同名</el-button>
            </div>
          </div>
          <div class="ai-faces" v-if="filteredPersons.length">
            <div v-for="p in filteredPersons" :key="p.id" class="ai-face">
              <div class="ava" @click="openPerson(p)"
                   @mouseenter="personHover(p)" @mouseleave="personLeave"
                   :title="pvHover === p.id && pvCache[p.id] && pvCache[p.id].length ? '' : '悬停预览最近录像'">
                <video v-if="pvHover === p.id && pvCache[p.id] && pvCache[p.id].length"
                       :src="'/media/' + pvCache[p.id][0].rel" autoplay muted loop playsinline preload="none"></video>
                <img v-if="p.first_sample" :src="'/api/ai/snapshot?sample_id=' + p.first_sample" />
                <div v-else class="ph">无快照</div>
              </div>
              <div class="nm" :title="p.name">{{ p.name }}</div>
              <div class="sub">{{ p.samples }} 样本 · {{ p.videos }} 录像</div>
              <div class="ops">
                <el-button size="small" text type="primary" @click="renamePerson(p)">改名</el-button>
                <el-button size="small" text @click="mergePerson(p)">合并</el-button>
              </div>
            </div>
          </div>
          <el-empty v-else-if="persons.length" description="无匹配人员" :image-size="60" />
          <el-empty v-else description="分析录像后，在此确认新人员" :image-size="72" />
        </div>
      </template>

      <template v-else-if="tab === 'reviews'">
        <div class="card">
          <div class="card-title" style="display:flex;justify-content:space-between;align-items:center">
            <span>待确认面孔 <span style="color:#8b98ad;font-size:14px">({{ reviews.length }})</span></span>
            <span style="color:var(--text-3);font-size:12px;font-weight:400">按相似度列出已知候选 · 确认后自动入库用于后续匹配</span>
          </div>
          <div v-for="r in reviews" :key="r.id"
               style="display:flex;gap:16px;padding:16px 0;border-bottom:1px solid rgba(139,152,173,.14);align-items:flex-start">
            <div style="width:120px;height:120px;flex:none;border-radius:10px;overflow:hidden;background:rgba(139,152,173,.12);cursor:pointer"
                 title="点击查看视频对应时间点" @click="openPlayer(r.video_rel, r.ts)">
              <img :src="'/api/ai/review-snapshot?id=' + r.id"
                   style="width:100%;height:100%;object-fit:cover" />
            </div>
            <div style="flex:1;min-width:0">
              <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
                <el-tag size="small" type="info">{{ r.video_rel.split('/').pop() }}</el-tag>
                <el-tag v-if="r.category" size="small">{{ catLabels[r.category] || r.category }}</el-tag>
                <span style="color:#8b98ad;font-size:12px">{{ fmtTs(r.ts) }} 处出现 · 清晰度 {{ Math.round((r.quality || 0) * 100) }}%</span>
              </div>
              <div style="margin:10px 0 6px;color:var(--text-2);font-size:13px">这张面孔是谁？库中没有就新建人员：</div>
              <el-radio-group v-model="r._choice" size="small">
                <el-radio v-for="c in r.candidates" :key="c.pid" :value="String(c.pid)">
                  <span style="display:inline-flex;align-items:center;gap:6px">
                    <img v-if="c.sample_id" :src="'/api/ai/snapshot?sample_id=' + c.sample_id"
                         style="width:24px;height:24px;border-radius:50%;object-fit:cover" />
                    {{ c.name }}
                    <span style="color:#8b98ad;font-size:12px">{{ (c.sim * 100).toFixed(1) }}%</span>
                  </span>
                </el-radio>
                <el-radio value="__new__">新人员</el-radio>
              </el-radio-group>
              <el-select v-model="r._choice" size="small" filterable clearable
                         placeholder="或从人员库选择…"
                         style="width:190px;margin-left:10px;vertical-align:middle">
                <el-option v-for="p in allPersons" :key="p.id"
                           :label="p.name + (p.status === 'pending' ? '（待确认人员）' : '')"
                           :value="String(p.id)" />
              </el-select>
              <div v-if="r._choice === '__new__'" style="margin-top:8px">
                <el-input v-model="r._name" size="small" placeholder="新人员名称" style="width:220px" />
              </div>
              <div style="margin-top:10px;display:flex;gap:8px">
                <el-button size="small" type="primary" :disabled="!r._choice" @click="resolveReview(r, 'confirm')">确认归属</el-button>
                <el-button size="small" @click="resolveReview(r, 'dismiss')">都不是 · 忽略</el-button>
              </div>
            </div>
          </div>
          <el-empty v-if="!reviews.length" description="暂无待确认面孔" :image-size="72" />
        </div>
      </template>

      <template v-else-if="tab === 'results'">
        <div class="card">
          <div class="card-title" style="display:flex;justify-content:space-between;align-items:center">
            <span>识别结果 <span style="color:#8b98ad;font-size:14px">({{ videosTotal }})</span></span>
            <el-select v-model="videoCat" size="small" style="width:150px" @change="filterCat">
              <el-option label="全部分类" value="all" />
              <el-option label="未分析" value="none" />
              <el-option v-for="(l, c) in catLabels" :key="c" :label="l" :value="c" />
            </el-select>
          </div>
          <div class="ai-results" v-if="videos.length">
            <div v-for="v in videos" :key="v.rel" class="ai-result" @click="openPlayer(v.rel)"
                 @mouseenter="previewRel = v.rel" @mouseleave="previewRel = ''">
              <div class="im">
                <video v-if="previewRel === v.rel" :src="'/media/' + v.rel" autoplay muted loop
                       playsinline preload="none"></video>
                <img v-else loading="lazy" :src="v.thumb_url" alt="" />
                <div class="tag">
                  <span class="ai-badge" v-if="v.ai" :style="{ color: catColors[v.ai.category], borderColor: catColors[v.ai.category] + '55' }">{{ catLabels[v.ai.category] || v.ai.category }}</span>
                  <span class="ai-badge" v-else style="color:#8b98ad">未分析</span>
                </div>
                <div class="ai-acts">
                  <span v-if="!v.ai" class="ai-act" @click.stop="analyzeOne(v.rel)" title="立即分析该录像">
                    <el-icon><VideoPlay /></el-icon> 分析</span>
                  <span v-else class="ai-act" :class="{ warn: v.ai.category === 'ERROR' }"
                        @click.stop="reanalyze(v)" title="按当前人员库重新分析该录像（旧关联会被重建）">
                    <el-icon><Refresh /></el-icon> 重析</span>
                  <span class="ai-act" @click.stop="openVideoDetail(v)" title="查看识别到的人员并编辑面孔">
                    <el-icon><Edit /></el-icon> 人员 / 面孔</span>
                </div>
              </div>
              <div class="meta">
                <div class="t" :title="v.name">{{ v.event_time || v.name }}</div>
                <div>{{ v.event_label }}<template v-if="v.ai && v.ai.person_count"> · {{ v.ai.person_count }} 人</template> · {{ fmtDuration(v.duration) }}</div>
              </div>
            </div>
          </div>
          <el-empty v-else description="该分类暂无录像" :image-size="72" />
          <div class="ai-page-row" v-if="videosTotal > PAGE_SIZE">
            <el-pagination background layout="prev, pager, next" :total="videosTotal"
                           :page-size="PAGE_SIZE" :current-page="videoPage"
                           @current-change="p => { videoPage = p; loadVideos(); }" />
          </div>
        </div>
      </template>

      <template v-else>
        <div class="card" style="max-width:760px">
          <div class="card-title">识别引擎与设置</div>
          <div class="ai-model-row"><span>YuNet · 人脸检测</span>
            <span :style="{ color: st.models.yunet.ready ? '#6ee7c2' : '#ffcf8a' }">{{ st.models.yunet.ready ? (st.builtin ? '镜像内置' : '就绪') : '未下载' }}</span></div>
          <div class="ai-model-row"><span>ArcFace · 特征识别（512 维）</span>
            <span :style="{ color: st.models.arcface && st.models.arcface.ready ? '#6ee7c2' : '#ffcf8a' }">{{ st.models.arcface && st.models.arcface.ready ? (st.builtin ? '镜像内置' : '就绪') : '未下载' }}</span></div>
          <div class="ai-model-row"><span>SFace · 人脸对齐（不再做特征）</span>
            <span :style="{ color: st.models.sface.ready ? '#6ee7c2' : '#ffcf8a' }">{{ st.models.sface.ready ? (st.builtin ? '镜像内置' : '就绪') : '未下载' }}</span></div>
          <div class="ai-model-row"><span>OpenCV 推理引擎（CPU 回退）</span>
            <span :style="{ color: st.opencv ? '#6ee7c2' : '#ff9aab' }">{{ st.opencv ? '已安装' : '未安装' }}</span></div>
          <div class="ai-model-row"><span>实际推理设备</span>
            <span :style="{ color: st.engine && st.engine.device === 'gpu' ? '#6ee7c2' : '#8b98ad' }">
              {{ st.engine ? (st.engine.backend + ' · ' + st.engine.device.toUpperCase() + (st.engine.probe_ms ? ' · 实测 ' + st.engine.probe_ms + 'ms' : '')) : '—' }}
            </span></div>
          <div class="ai-model-row"><span>GPU 设备节点（/dev/dri）</span>
            <span :style="{ color: st.engine && st.engine.dri_ready ? '#6ee7c2' : '#ffcf8a' }">
              {{ st.engine && (st.engine.dri_ready || st.engine.device === 'gpu') ? (st.engine.gpu_device || 'renderD128 已就绪') : '未映射（自动使用 CPU）' }}
            </span></div>
          <div v-if="!st.ready" style="margin:8px 0 4px">
            <el-button size="small" type="primary" :loading="st.downloading" @click="downloadModels">下载模型</el-button>
          </div>
          <div class="ai-divider"></div>
          <el-form label-width="96px" size="small" style="margin-top:4px">
            <el-form-item label="匹配阈值">
              <div class="thr-row">
                <el-slider v-model="cfg.ai_match_threshold" :min="0.2" :max="0.8" :step="0.01" class="thr-slider" />
                <span class="thr-val">{{ Number(cfg.ai_match_threshold).toFixed(3) }}</span>
              </div>
            </el-form-item>
            <el-form-item label="抽帧密度">
              <el-input-number v-model="cfg.ai_sample_fps" :min="0.5" :max="10" :step="0.5" size="small" />
              <span class="thr-hint">每秒抽几帧分析（帧/秒）。越高越不易漏掉短暂露脸，耗时按比例增加；默认 3</span>
            </el-form-item>
            <el-form-item label="帧数上限">
              <el-input-number v-model="cfg.ai_max_frames" :min="30" :max="1000" :step="30" size="small" />
              <span class="thr-hint">单个视频最多分析的帧数，防止长视频失控；超限时按视频时长自动摊薄密度</span>
            </el-form-item>
            <el-form-item label="无人进回收站">
              <el-switch v-model="cfg.ai_recycle_empty" />
            </el-form-item>
            <el-form-item label="自动分析">
              <el-switch v-model="cfg.ai_auto_analyze" />
              <span class="thr-hint">新录像保存后自动加入识别队列</span>
            </el-form-item>
            <el-form-item label="推理后端">
              <el-radio-group v-model="cfg.ai_backend">
                <el-radio-button value="auto">自动</el-radio-button>
                <el-radio-button value="cpu">CPU</el-radio-button>
                <el-radio-button value="gpu">GPU 优先</el-radio-button>
                <el-radio-button value="openvino">OpenVINO</el-radio-button>
              </el-radio-group>
              <span class="thr-hint">仅当模型真实推理成功且 GPU/CPU 交叉校验通过时才启用 GPU，否则自动回退 CPU</span>
            </el-form-item>
            <el-form-item label="分析并行数">
              <el-input-number v-model="cfg.ai_workers" :min="1" :max="8" size="small" />
              <span class="thr-hint">队列积压时可增加，建议 2~4（N5105）</span>
            </el-form-item>
            <el-form-item label="CPU 线程">
              <el-input-number v-model="cfg.ai_cpu_threads" :min="1" :max="16" size="small" />
              <span class="thr-hint">单个分析任务的 OpenCV 线程数</span>
            </el-form-item>
            <el-form-item label="CPU 限载 (%)">
              <el-input-number v-model="cfg.cpu_load_limit" :min="0" :max="100" size="small" />
              <span class="thr-hint">超过该负载暂停派发新任务，0 为不限载</span>
            </el-form-item>
            <el-form-item>
              <el-button type="primary" size="small" @click="saveCfg">保存设置</el-button>
            </el-form-item>
          </el-form>
          <div style="color:var(--text-3);font-size:12px">0.42 为 ArcFace（512 维）默认匹配阈值，调低更容易匹配，调高更严格；换模型后旧阈值不可复用</div>
        </div>
      </template>

      <el-dialog v-model="videoDlg.open" width="720px"
                 :title="videoDlg.item ? ('AI 详情 · ' + (videoDlg.item.event_time || videoDlg.item.name)) : 'AI 详情'">
        <div v-if="videoDlg.item && videoDlg.item.ai && videoDlg.item.ai.error"
             class="ai-badge" style="color:#ff9aab;margin-bottom:10px;display:inline-block">
          分析失败：{{ videoDlg.item.ai.error }}
        </div>
        <div style="margin-bottom:12px;color:var(--text-2);font-size:13px">
          本视频识别到 {{ videoDlg.persons.length }} 名人员，可确认命名、忽略、合并或删除错误面孔样本：
        </div>
        <div v-for="p in videoDlg.persons" :key="p.id"
             style="border:1px solid var(--border);border-radius:12px;padding:12px;margin-bottom:12px">
          <div style="display:flex;align-items:center;gap:10px;margin-bottom:10px">
            <div class="ai-face" style="width:auto">
              <div class="ava" style="width:48px;height:48px;border-radius:10px;cursor:default">
                <img v-if="p.first_sample" :src="'/api/ai/snapshot?sample_id=' + p.first_sample" />
                <div v-else class="ph" style="line-height:48px;font-size:11px">无</div>
              </div>
            </div>
            <div style="flex:1">
              <div style="color:var(--text-1);font-size:14px">{{ p.name }}
                <span v-if="p.status === 'pending'" class="ai-badge" style="color:#ffcf8a;margin-left:6px">待确认</span>
                <span v-else-if="p.status === 'known'" class="ai-badge" style="color:#6ee7c2;margin-left:6px">已知</span>
                <span v-else-if="p.status === 'ignored'" class="ai-badge" style="color:#8b98ad;margin-left:6px">已忽略</span>
              </div>
              <div style="font-size:12px;color:var(--text-3)">{{ p.note || '无备注' }}</div>
            </div>
            <div style="display:flex;gap:6px">
              <el-button size="small" type="primary" @click="renamePerson(p)">确认命名</el-button>
              <el-button size="small" @click="mergePerson(p)">合并</el-button>
              <el-button size="small" type="warning" plain @click="ignorePerson(p)">忽略</el-button>
            </div>
          </div>
          <div style="display:flex;flex-wrap:wrap;gap:8px">
            <div v-for="s in p.samples" :key="s.id" style="width:88px;text-align:center">
              <img :src="'/api/ai/snapshot?sample_id=' + s.id"
                   style="width:88px;height:88px;object-fit:cover;border-radius:8px;background:#131a29;cursor:pointer"
                   title="点击定位到视频对应时间点"
                   @click="openPlayer(s.video_rel, s.ts)" />
              <div style="font-size:11px;color:#8b98ad;margin-top:2px">{{ fmtTs(s.ts) }} · 质量 {{ s.quality }}</div>
              <el-button size="small" type="danger" text @click="delSample(s)">删除</el-button>
            </div>
          </div>
        </div>
        <el-empty v-if="!videoDlg.persons.length" description="该视频未识别到可编辑的人员" :image-size="72" />
      </el-dialog>

      <el-dialog v-model="detailDlg.open" :title="detailDlg.person ? detailDlg.person.name : '人员详情'" width="620px">
        <template v-if="detailDlg.person">
          <div style="margin-bottom:12px">
            <div style="color:var(--text-2);font-size:13px;margin-bottom:8px">关联录像（{{ detailDlg.videos.length }} 条，点击播放，悬停预览）</div>
            <div class="ai-results" v-if="detailDlg.videos.length" style="max-height:230px;overflow-y:auto;padding-right:4px">
              <div v-for="v in detailDlg.videos" :key="v.rel" class="ai-result"
                   @click="openPlayer(v.rel)"
                   @mouseenter="previewRel = v.rel" @mouseleave="previewRel = ''">
                <div class="im">
                  <video v-if="previewRel === v.rel" :src="'/media/' + v.rel" autoplay muted loop
                         playsinline preload="none"></video>
                  <img v-else loading="lazy" :src="v.thumb_url" alt="" />
                  <div class="tag">
                    <span class="ai-badge" v-if="v.ai" :style="{ color: catColors[v.ai.category], borderColor: catColors[v.ai.category] + '55' }">{{ catLabels[v.ai.category] || v.ai.category }}</span>
                  </div>
                </div>
                <div class="meta">
                  <div class="t">{{ v.event_time || v.name }}</div>
                  <div>{{ v.event_label }} · {{ fmtDuration(v.duration) }}</div>
                  <el-button size="small" text type="danger" style="margin-left:-6px"
                             @click.stop="unlinkVideo(v)">取消关联</el-button>
                </div>
              </div>
            </div>
            <el-empty v-else description="暂无关联录像" :image-size="60" />
          </div>
          <div style="border-top:1px solid var(--border);padding-top:12px;margin-bottom:4px">
            <div style="color:var(--text-2);font-size:13px;margin-bottom:8px">面孔样本</div>
            <div style="display:flex;flex-wrap:wrap;gap:10px">
              <div v-for="s in detailDlg.samples" :key="s.id" style="width:120px">
                <img :src="'/api/ai/snapshot?sample_id=' + s.id"
                     style="width:120px;height:120px;object-fit:cover;border-radius:10px;background:#131a29;cursor:pointer"
                     title="点击定位到视频对应时间点"
                     onerror="this.style.opacity=.2"
                     @click="openPlayer(s.video_rel, s.ts)" />
                <div style="font-size:11px;color:#8b98ad;margin-top:3px">
                  {{ fmtTs(s.ts) }} · 质量 {{ s.quality }}
                  <el-tag size="small" :type="s.verified ? 'success' : 'warning'"
                          style="margin-left:4px;transform:scale(.85)">{{ s.verified ? '已确认' : '自动' }}</el-tag>
                </div>
                <el-button size="small" type="danger" plain style="margin-top:3px" @click="delSample(s)">删除样本</el-button>
              </div>
            </div>
            <el-empty v-if="!detailDlg.samples.length" description="无样本" :image-size="60" />
          </div>
          <div style="margin-top:12px;display:flex;gap:8px">
            <el-button type="primary" @click="renamePerson(detailDlg.person)">确认命名</el-button>
            <el-button @click="mergePerson(detailDlg.person)">合并到已有人员</el-button>
          </div>
        </template>
      </el-dialog>
    </template>
  </div>`,
};

/* ---------------- 路由与外壳 ---------------- */
const ROUTES = [
  { path: '/', label: '监控首页', icon: 'Odometer' },
  { path: '/videos', label: '录像管理', icon: 'VideoCamera' },
  { path: '/events', label: '事件记录', icon: 'Bell' },
  { path: '/storage', label: '存储管理', icon: 'Coin' },
  { path: '/devices', label: '设备管理', icon: 'Cpu' },
  { path: '/notifications', label: '消息通知', icon: 'ChatDotRound' },
  { path: '/cloud', label: '云端录像', icon: 'Cloudy' },
  { path: '/ai', label: 'AI 识别', icon: 'MagicStick' },
  { path: '/tasks', label: '任务进度', icon: 'DataLine' },
  { path: '/recycle', label: '回收站', icon: 'Delete' },
  { path: '/settings', label: '系统设置', icon: 'Setting' },
  { path: '/logs', label: '运行日志', icon: 'Document' },
];
const VIEWS = {
  '/': DashboardView, '/videos': VideosView, '/events': EventsView, '/storage': StorageView,
  '/devices': DevicesView, '/notifications': NotificationsView, '/cloud': CloudView,
  '/ai': AiView, '/tasks': ProgressView,
  '/recycle': RecycleView, '/settings': SettingsView, '/logs': LogsView,
};

function parseHash() {
  let h = (location.hash || '').replace(/^#/, '') || '/';
  if (h.length > 1 && h.endsWith('/')) h = h.slice(0, -1);
  const [path] = h.split('?');
  return path || '/';
}

const Shell = {
  setup() {
    const route = ref(parseHash());
    const go = (p) => { location.hash = p; };
    const onHash = () => { route.value = parseHash(); };
    let poll = null;
    onMounted(() => {
      window.addEventListener('hashchange', onHash);
      refreshBadges();
      poll = setInterval(() => { if (store.authed) refreshBadges(); }, 10000);
    });
    onUnmounted(() => {
      window.removeEventListener('hashchange', onHash);
      if (poll) clearInterval(poll);
    });
    const current = computed(() => VIEWS[route.value]
      || (route.value.startsWith('/ai') ? AiView : DashboardView));
    const currentRoute = computed(() =>
      ROUTES.find(r => route.value === r.path || route.value.startsWith(r.path + '/')) || ROUTES[0]);
    async function logout() {
      try { await api('/api/auth/logout', { method: 'POST' }); } catch (e) {}
      store.authed = false;
    }
    function openBell() { go('/notifications'); }
    return { ROUTES, route, go, current, currentRoute, store, logout, openBell };
  },
  template: `
  <div class="shell">
    <aside class="sidebar">
      <div class="side-logo">
        <div class="mark"><el-icon><Lock /></el-icon></div>
        <div class="txt"><b>{{ store.system_name }}</b><span>Smart Lock Vision</span></div>
      </div>
      <div v-for="r in ROUTES" :key="r.path" class="nav-item"
           :class="{ active: route === r.path || route.startsWith(r.path + '/') }" @click="go(r.path)">
        <el-icon><component :is="r.icon" /></el-icon><span class="label">{{ r.label }}</span>
        <span v-if="r.path === '/notifications' && store.unread" class="nav-badge">{{ store.unread }}</span>
      </div>
      <div class="side-foot">
        智能锁视频监控中心<br>v{{ store.version }} · 本地私有部署
      </div>
    </aside>

    <div class="main">
      <header class="topbar">
        <h1>{{ currentRoute.label }}</h1>
        <span class="crumbs">智能锁视频监控中心 / {{ currentRoute.label }}</span>
        <span class="spacer"></span>
        <div class="icon-btn" @click="openBell" title="消息通知">
          <el-icon><Bell /></el-icon>
          <span v-if="store.unread" class="dot"></span>
        </div>
        <div class="user-chip">
          <span class="ava">A</span>
          <span>管理员</span>
        </div>
        <div class="icon-btn" @click="logout" title="退出登录">
          <el-icon><SwitchButton /></el-icon>
        </div>
      </header>
      <main class="content">
        <component :is="current" />
      </main>
    </div>
    <player-dialog />
  </div>`,
};

/* ---------------- 启动 ---------------- */
const App = {
  components: { LoginView, Shell },
  setup() {
    const ready = ref(false);
    async function boot() {
      try {
        const s = await fetch('/api/auth/status').then(r => r.json());
        store.initialized = s.initialized;
        store.authed = s.authed;
        store.system_name = s.system_name || store.system_name;
        store.version = s.version || '';
        store.notify_desktop = !!s.notify_desktop;
      } catch (e) { /* ignore */ }
      finally { ready.value = true; }
      if (store.authed) refreshBadges();
    }
    function onLogin() { store.authed = true; refreshBadges(); }
    onMounted(boot);
    return { ready, store, onLogin };
  },
  template: `
  <div v-if="!ready" style="height:100vh;display:flex;align-items:center;justify-content:center;color:#6b7994">
    正在加载…
  </div>
  <login-view v-else-if="!store.authed" @done="onLogin" />
  <shell v-else />`,
};

const app = createApp(App);
app.use(ElementPlus);
for (const [name, comp] of Object.entries(ElementPlusIconsVue)) {
  app.component(name, comp);
}
app.component('player-dialog', PlayerDialog);
app.component('gpu-alert-box', GpuAlertBox);
app.mount('#app');
