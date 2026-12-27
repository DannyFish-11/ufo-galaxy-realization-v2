const { app, BrowserWindow, globalShortcut, ipcMain, dialog, screen, clipboard } = require('electron');
// 面板画布的尺寸与缩放 —— 面板（打包进去）和这里共用同一份。
const PanelStage = require('./renderer/panel_stage.js');
const { watchClipboard } = require('./clipboard_watch.js');
let stopClipboardWatch = null;   // 剪贴板提示的停止函数（app 就绪后才开始看）
const path = require('path');
const fs = require('fs');
const { spawn, spawnSync } = require('child_process');

// 应用图标：Windows 用多尺寸 .ico（任务栏/窗口才正确显示），其余平台用 .png。
const ICON_PATH = path.join(
    __dirname, 'assets', process.platform === 'win32' ? 'icon.ico' : 'icon.png'
);
// Windows 任务栏图标身份：未设置 AppUserModelId 时，从源码运行的 Electron 会沿用
// electron.exe 的默认原子图标（用户看到「图标没显示/很怪」）。显式设置后任务栏才
// 关联到本应用并显示自定义图标。
if (process.platform === 'win32') {
    app.setAppUserModelId('ai.galaxy.desktop');
}

// ── 透明全屏覆盖层稳定性（GPU 自适应）──
// mainWindow 是 transparent + fullscreen + alwaysOnTop 的覆盖层。
// **渲染已经不走 WebGL 了**：原来那套手写全屏片元着色器（renderer/webgl/context.js +
// shaders/lumiv.frag）在下面这条软件渲染路径上实测 1080p 每帧 735ms（1.4fps）——
// 不是慢，是不能用。现在整套改成 CSS（渐变 + 3D transform + 遮罩）交给合成器，
// 有 GPU 走 GPU、没有就走软件光栅，两条路都便宜。见 renderer/app.js 的模块头。
// 在部分 Windows GPU/驱动（尤其笔记本双显卡/混合输出）上，透明窗口 + GPU 合成会让
// GPU 进程崩溃 → 窗口关闭 → window-all-closed → app.quit() → 闪退循环。
// 策略：默认【开启】硬件加速（有独显的机器走 GPU、更流畅）；只有当启动器在检测到
// GPU 模式反复崩溃后注入 GALAXY_ELECTRON_GPU=0 时，才禁用硬件加速（软件渲染兜底）。
// 这样按机器实际情况自适应，无需用户手动判断有没有 GPU。
const SOFTWARE_RENDER = ['0', 'false', 'no', 'off'].includes(
    String(process.env.GALAXY_ELECTRON_GPU || '').trim().toLowerCase());
// 第三级降级：GALAXY_ELECTRON_BASIC=1 时放弃透明特效，用不透明小窗承载三态覆盖层
// （由启动器在"软件渲染也反复崩溃"后注入 —— 功能保留，只丢透明合成）。
const BASIC_MODE = ['1', 'true', 'yes', 'on'].includes(
    String(process.env.GALAXY_ELECTRON_BASIC || '').trim().toLowerCase());
if (SOFTWARE_RENDER || BASIC_MODE) {
    try {
        // 根因修复（真机日志：切"软件渲染"后 60s 内又崩 5 次 → 放弃）：
        // app.disableHardwareAcceleration() 只是关掉渲染层的硬件加速，Chromium 仍会
        // 拉起 GPU 进程做窗口【合成】(compositing)。在无独显的 Windows 上，透明窗口 +
        // GPU 合成正是崩溃点 —— 所以之前的"软件渲染模式"其实没退出 GPU 合成路径，
        // 崩的还是同一个地方。必须同时追加 --disable-gpu 与 --disable-gpu-compositing
        // 命令行开关（等价于用户手动 electron --disable-gpu），才是真正的纯软件渲染。
        app.disableHardwareAcceleration();
        app.commandLine.appendSwitch('disable-gpu');
        app.commandLine.appendSwitch('disable-gpu-compositing');
        console.error('[Main] 已禁用硬件加速 + GPU 合成（纯软件渲染' +
            (BASIC_MODE ? '，且启用不透明 basic 窗口降级' : '，GALAXY_ELECTRON_GPU=0') + '）');
    } catch (_e) { /* older electron may not support; non-fatal */ }
}

// ── GPU / 渲染进程崩溃诊断 ──
// 把崩溃原因打到 stdout（→ logs/electron.log），便于定位「闪退循环」根因。
app.on('gpu-process-gone', (_e, details) => {
    console.error('[Main] gpu-process-gone:', JSON.stringify(details));
});
app.on('child-process-gone', (_e, details) => {
    console.error('[Main] child-process-gone:', JSON.stringify(details));
});
app.on('render-process-gone', (_e, _wc, details) => {
    console.error('[Main] render-process-gone:', JSON.stringify(details));
});

// ── 单实例锁 ──
// 端口 EADDRINUSE 崩溃最常见的根因就是"已有一个实例在跑"。单实例锁从源头
// 杜绝第二个进程争抢 IPC 端口；后来者直接退出，并唤起已存在的窗口。
const gotSingleInstanceLock = app.requestSingleInstanceLock();
if (!gotSingleInstanceLock) {
    console.warn('[Main] 已有 Galaxy 桌面实例在运行，本实例退出。');
    app.quit();
} else {
    app.on('second-instance', () => {
        // 第二个实例被拉起时，把已有主窗口带到前台
        if (mainWindow && !mainWindow.isDestroyed()) {
            if (mainWindow.isMinimized()) mainWindow.restore();
            mainWindow.show();
            mainWindow.focus();
        }
    });
}

// ── 主进程兜底 ──
// 任何未捕获异常都记录而不是直接弹出系统级崩溃框并杀进程。覆盖层与快捷键
// 应当尽可能保持存活，宁可某个子功能降级也不要整个外壳消失。
process.on('uncaughtException', (err) => {
    console.error('[Main] Uncaught exception (kept alive):', err);
});
process.on('unhandledRejection', (reason) => {
    console.error('[Main] Unhandled promise rejection (kept alive):', reason);
});

// PR-IPC: HTTP 接收端 — Python 后端推送到此端点，转发到前端 IPC
// 注意：9229 是 Node/V8 inspector 的默认端口（--inspect），会与调试器或
// 第二个实例冲突，导致 listen EADDRINUSE 崩溃主进程。改用独立端口，
// 并通过环境变量与 Python 端 (core/lumiv_websocket_bridge.py) 保持一致。
const IPC_HTTP_PORT = parseInt(process.env.GALAXY_IPC_PORT || '9231', 10);
// 配置 API 由统一网关 (unified_launcher / core.routes) 提供，监听 PORT(默认 9000)，
// 而非本进程的 IPC 接收端。此前误指向 9229 导致配置读写永远 404。
const PROJECT_ROOT = path.resolve(__dirname, '..');
function resolveGatewayPort() {
    const fromEnv = process.env.GALAXY_GATEWAY_PORT || process.env.PORT || '';
    const envPort = parseInt(fromEnv, 10);
    if (Number.isFinite(envPort) && envPort > 0) return envPort;
    try {
        const ep = path.join(PROJECT_ROOT, 'runtime', 'entrypoint.json');
        if (fs.existsSync(ep)) {
            const raw = fs.readFileSync(ep, 'utf-8');
            const data = JSON.parse(raw);
            const base = String(data?.api_base || '');
            const m = base.match(/:(\d+)(?:\/|$)/);
            if (m) {
                const p = parseInt(m[1], 10);
                if (Number.isFinite(p) && p > 0) return p;
            }
        }
    } catch (_e) {}
    return 9000;
}
const GATEWAY_PORT = resolveGatewayPort();
// 刻意用 127.0.0.1 而不是 localhost:网关(uvicorn)绑的是 `0.0.0.0`,那是
// **仅 IPv4** 的监听。而 Windows 上 `localhost` 会先解析到 IPv6 的 ::1,
// 走到那一侧只会 ECONNREFUSED。127.0.0.1 直指 IPv4 环回,不给解析顺序留活口。
const GATEWAY_HOST = '127.0.0.1';
const GATEWAY_BASE = `http://${GATEWAY_HOST}:${GATEWAY_PORT}`;
let ipcHttpServer = null;

// ── 本机 API 令牌 ──
// 鉴权默认已翻成开启（core/auth.py::is_auth_enabled）。面板与网关同机同盘，
// 直接读后端首次启动自签的那个令牌即可，用户不用配任何东西。
//
// 路径必须与 Python 侧 core/auth.py::_local_token_path 一致：
// ``$GALAXY_DATA_DIR/api_token.json``，未设时落到 **后端进程 cwd** 下的 data/。
// 后端就是本进程用 cwd: PROJECT_ROOT 拉起来的（见下方 spawn），所以这里也用
// PROJECT_ROOT —— 用 process.cwd() 会在"从别处启动 Electron"时指到另一个目录，
// 表现成"面板全部 401 而后端明明是好的"。
function localApiTokenPath() {
    const base = String(process.env.GALAXY_DATA_DIR || '').trim() || path.join(PROJECT_ROOT, 'data');
    return path.join(base, 'api_token.json');
}

let _tokenCache = { mtimeMs: -1, token: null };

/**
 * 取当前生效的本机令牌；取不到返回 null。
 *
 * 显式配置优先（与 Python 侧 get_active_tokens 的优先级同源），否则读自签文件。
 *
 * 缓存的取舍：这个函数挂在每一个请求上，所以**内容**按 mtime 缓存（重签会换
 * mtime，缓存自然失效，不会一直发一枚旧令牌）。但"文件不存在"这个结论**不缓存**
 * —— 后端签令牌发生在它自己启动的时候，很可能晚于这里第一次询问；记住"没有"
 * 会让面板一直 401 到用户重启桌面。每次多一个 statSync，值这个价。
 */
function resolveLocalApiToken() {
    const fromEnv = String(process.env.GALAXY_API_TOKEN || '').trim();
    if (fromEnv) return fromEnv;
    const envList = String(process.env.GALAXY_API_TOKENS || '').trim();
    if (envList) {
        const first = envList.split(',').map((s) => s.trim()).filter(Boolean)[0];
        if (first) return first;
    }

    const file = localApiTokenPath();
    let st = null;
    try {
        st = fs.statSync(file);
    } catch (_e) {
        // 文件还不在（后端可能还没起完）。刻意不记住这个结论。
        _tokenCache = { mtimeMs: -1, token: null };
        return null;
    }
    if (_tokenCache.token && _tokenCache.mtimeMs === st.mtimeMs) {
        return _tokenCache.token;
    }
    try {
        const data = JSON.parse(fs.readFileSync(file, 'utf-8'));
        const token = String((data && data.token) || '').trim() || null;
        _tokenCache = { mtimeMs: st.mtimeMs, token };
        return token;
    } catch (e) {
        // 文件在但读不出 ≠ 还没签过。留痕 —— 静默当成"没有"的话，用户看到的
        // 只是"面板空白"，查不到是令牌坏了。
        console.warn('[Main] 本机令牌文件存在但读不出（不等于没签过）:', file, e && e.message);
        _tokenCache = { mtimeMs: st.mtimeMs, token: null };
        return null;
    }
}

/**
 * 这个 URL 是不是发往本机网关。
 *
 * 令牌等价于这台机器的钥匙，**只能**往本机网关带。所以这里是白名单判定，
 * 不是黑名单：主机必须是环回地址，端口必须正好是网关端口。少一个条件，
 * 令牌就可能跟着某个第三方请求（字体、遥测、任意 http(s) 资源）出门。
 */
function isLocalGatewayUrl(url) {
    let u;
    try {
        u = new URL(String(url));
    } catch (_e) {
        return false;  // 解析不了就当成不是 —— 判不明白时不给令牌
    }
    if (!['http:', 'https:', 'ws:', 'wss:'].includes(u.protocol)) return false;
    const host = u.hostname.replace(/^\[|\]$/g, '');
    if (!['127.0.0.1', 'localhost', '::1'].includes(host)) return false;
    return u.port === String(GATEWAY_PORT);
}

/**
 * 给主进程自己发出的请求补上令牌。
 *
 * 上面那个 onBeforeSendHeaders 钩子**只管渲染进程**（session.webRequest 拦的是
 * 页面发出的请求）。主进程里这些 `fetch(GATEWAY_BASE + ...)` 走的是 Node 的
 * 全局 fetch，根本不经过 session —— 只装那一个钩子的话，配置读写、面板 feed、
 * 桌面感知帧上传会在鉴权开启后全部 401，而且因为都在 try/catch 里，表现成
 * "配置存不上、感知没画面"，看不出是鉴权。
 */
function withLocalAuth(url, options) {
    const opts = { ...(options || {}) };
    try {
        const token = resolveLocalApiToken();
        if (token && isLocalGatewayUrl(url)) {
            opts.headers = { ...(opts.headers || {}), Authorization: `Bearer ${token}` };
        }
    } catch (e) {
        console.warn('[Main] 注入 API 令牌失败:', e && e.message);
    }
    return opts;
}

// 桌面连续感知（摄像头/麦克风/屏幕）。
// 隐私处理：首次启动弹一次「授权」对话框；授权后持久化记住，之后每次启动自动开启，
// 省得手动设环境变量。可用 GALAXY_DESKTOP_PERCEPTION=1/0 强制覆盖（跳过询问）。
const PERCEPTION_INTERVAL_MS = parseInt(process.env.GALAXY_DESKTOP_PERCEPTION_INTERVAL_MS || '2000', 10);
let perceptionEnabled = false;   // 运行期最终状态，由 env 覆盖或持久化授权决定

function _perceptionConsentFile() {
    try {
        return path.join(app.getPath('userData'), 'perception_consent.json');
    } catch (e) {
        return null;
    }
}
function _readPerceptionConsent() {
    try {
        const fs = require('fs');
        const f = _perceptionConsentFile();
        if (f && fs.existsSync(f)) return JSON.parse(fs.readFileSync(f, 'utf-8'));
    } catch (e) { /* ignore */ }
    return null;
}
function _writePerceptionConsent(granted) {
    try {
        const fs = require('fs');
        const f = _perceptionConsentFile();
        if (f) fs.writeFileSync(f, JSON.stringify({ granted: !!granted, ts: Date.now() }), 'utf-8');
    } catch (e) { /* ignore */ }
}
// 解析最终的感知开关：env 强制 > 已持久化授权 > 首次弹框询问。
async function resolvePerceptionConsent() {
    const env = String(process.env.GALAXY_DESKTOP_PERCEPTION || '').trim().toLowerCase();
    if (['1', 'true', 'yes', 'on'].includes(env)) { perceptionEnabled = true; return; }
    if (['0', 'false', 'no', 'off'].includes(env)) { perceptionEnabled = false; return; }
    const saved = _readPerceptionConsent();
    if (saved && typeof saved.granted === 'boolean') { perceptionEnabled = saved.granted; return; }
    // 首次：弹一次授权框
    try {
        const { response } = await dialog.showMessageBox({
            type: 'question',
            buttons: ['授权', '暂不'],
            defaultId: 0,
            cancelId: 1,
            title: 'Galaxy 多模态感知授权',
            message: '允许 Galaxy 使用摄像头、麦克风与屏幕画面？',
            detail: '授权后，Galaxy 在第一态(待机)会持续采集【摄像头+麦克风+屏幕】，让它知道你眼前是什么。\n' +
                '画面和声音只留最近几秒，存在本机内存里。你说话时、以及隔几分钟它自己看一眼时，会把当时的画面发给你选的模型：' +
                '选的是本地模型，就不出这台电脑；选的是云端 API，就会发到那一家。\n可随时在设置中关闭。\n（系统稍后还会再弹一次摄像头/麦克风权限，请一并允许。）',
        });
        perceptionEnabled = (response === 0);
        _writePerceptionConsent(perceptionEnabled);
    } catch (e) {
        perceptionEnabled = false;
    }
}

// ── Two-window architecture ──
// mainWindow  : Three-State Full-Screen AI (always on, never hidden)
// panelWindow : AI Control Panel — Colorless Lens (toggled by F12)
let mainWindow = null;
let panelWindow = null;
let isPanelVisible = false;
let managedBackendProcess = null;
let managedBackendOwned = false;
let backendStartPromise = null;
let backendLastError = '';
let backendLastLogTail = '';

const BACKEND_HEALTH_TIMEOUT_MS = 2500;
const BACKEND_START_TIMEOUT_MS = 90000;
const BACKEND_POLL_INTERVAL_MS = 1000;
const BACKEND_START_ARGS = ['--backend'];
// Base64 payload cap: 15,000,000 bytes (~15 MB decimal), to avoid oversized frame pressure.
const MAX_PERCEPTION_PAYLOAD_SIZE = 15_000_000;
const PERCEPTION_CB_FAIL_THRESHOLD = 3;
const PERCEPTION_CB_BASE_DELAY_MS = 2_000;
const PERCEPTION_CB_MAX_DELAY_MS = 60_000;

function _pythonExec() {
    return process.env.GALAXY_PYTHON_EXECUTABLE || process.env.PYTHON || (process.platform === 'win32' ? 'python' : 'python3');
}

async function _gatewayHealthy(timeoutMs = BACKEND_HEALTH_TIMEOUT_MS) {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), timeoutMs);
    try {
        const r = await fetch(`${GATEWAY_BASE}/health`, { signal: ctrl.signal });
        return r.ok;
    } catch (_e) {
        return false;
    } finally {
        clearTimeout(timer);
    }
}

// 端口上是否已经有人在监听(纯 TCP 连通性,不关心对方是不是我们的网关)。
// 这是"该不该再拉一套后端"的唯一可靠判据:端口被占时再 spawn 一套必然抢不到,
// 只会白白多跑一整套系统然后以 10048 崩掉。
function _portOccupied(timeoutMs = 1200) {
    return new Promise((resolve) => {
        const net = require('net');
        const sock = new net.Socket();
        let settled = false;
        const done = (v) => { if (!settled) { settled = true; sock.destroy(); resolve(v); } };
        sock.setTimeout(timeoutMs);
        sock.once('connect', () => done(true));
        sock.once('timeout', () => done(false));
        sock.once('error', () => done(false));
        sock.connect(GATEWAY_PORT, GATEWAY_HOST);
    });
}

// 端口有人监听时,耐心等它把 /health 服务起来。
// 为什么需要"耐心":真机上后端起来后还会继续跑 Podman 拉镜像、下载 NATS、
// 把本地大模型载进内存(无独显时纯 CPU 推理)——这些阶段会把机器压满,
// 单次 2.5s 的探测超时根本不能证明"网关不存在"。
async function _waitForGateway(budgetMs) {
    const start = Date.now();
    while (Date.now() - start < budgetMs) {
        if (await _gatewayHealthy()) return true;
        await new Promise((r) => setTimeout(r, BACKEND_POLL_INTERVAL_MS));
    }
    return false;
}

// 拉起本窗口的那一套后端还在不在(launcher/keep_alive.py 把它的 pid 放在环境里)。
// 窗口比网关先起来:这时端口还空着,自己再拉一套就成了两套抢同一个端口。
function _backendIsComing() {
    const pid = parseInt(process.env.GALAXY_BACKEND_PID || '', 10);
    if (!(pid > 0)) return false;
    try {
        process.kill(pid, 0);
        return true;
    } catch (e) {
        return e.code === 'EPERM';
    }
}

async function ensureGatewayOnline(autoStart = true) {
    const alreadyHealthy = await _gatewayHealthy();
    if (alreadyHealthy) {
        backendLastError = '';
        return { ok: true, reused: true };
    }
    if (!autoStart) {
        backendLastError = `网关不可达: ${GATEWAY_BASE}`;
        return { ok: false, error: backendLastError };
    }
    if (backendStartPromise) return backendStartPromise;
    backendStartPromise = (async () => {
        const nowHealthy = await _gatewayHealthy();
        if (nowHealthy) return { ok: true, reused: true };

        const waitUntil = Date.now() + BACKEND_START_TIMEOUT_MS;
        while (_backendIsComing()) {
            if (await _gatewayHealthy()) return { ok: true, reused: true };
            if (Date.now() > waitUntil) {
                backendLastError = `后端还在启动,${GATEWAY_BASE} 暂时没有应答;看启动窗口里停在哪一步。`;
                return { ok: false, error: backendLastError };
            }
            await new Promise((r) => setTimeout(r, BACKEND_POLL_INTERVAL_MS));
        }

        // ── 端口已被占用 → 绝不再拉第二套后端 ──
        // 真机实证(所有者 Windows 日志):这里原本不做任何检查,单次 /health 探测
        // 失败就 spawn 一套新的后端,它会去抢同一个 9000 端口,结果必然是
        // `[Errno 10048] ... 通常每个套接字地址只允许使用一次` —— 第二套系统白跑
        // 一遍再自杀,而真正健康的第一套后端始终好好地在那儿。
        // 端口上有人监听 = 已经有网关(或别的进程)拥有它,此时唯一正确的动作是等,
        // 不是再造一个必然失败的竞争者。
        if (await _portOccupied()) {
            const ok = await _waitForGateway(BACKEND_START_TIMEOUT_MS);
            if (ok) return { ok: true, reused: true };
            backendLastError =
                `端口 ${GATEWAY_PORT} 已被占用,但 ${GATEWAY_BASE}/health 在 ` +
                `${Math.round(BACKEND_START_TIMEOUT_MS / 1000)}s 内始终未就绪。` +
                '已【跳过】重复拉起后端(再起一套只会因端口冲突失败)。' +
                '若该端口被其它程序占用,请换端口或结束占用进程后重试。';
            return { ok: false, error: backendLastError, portBusy: true };
        }

        const py = _pythonExec();
        const script = path.join(PROJECT_ROOT, 'main.py');
        const args = [script, ...BACKEND_START_ARGS];
        const env = { ...process.env, GALAXY_GATEWAY_PORT: String(GATEWAY_PORT), PORT: String(GATEWAY_PORT) };
        try {
            const proc = spawn(py, args, { cwd: PROJECT_ROOT, env, stdio: ['ignore', 'pipe', 'pipe'] });
            managedBackendProcess = proc;
            managedBackendOwned = true;
            backendLastError = '';
            const _collect = (chunk) => {
                const line = String(chunk || '');
                backendLastLogTail = (backendLastLogTail + line).slice(-6000);
            };
            proc.stdout?.on('data', _collect);
            proc.stderr?.on('data', _collect);
            proc.on('exit', (code, signal) => {
                if (!managedBackendOwned) return;
                if (!(code === 0 || signal === 'SIGTERM')) {
                    backendLastError = `后端进程退出 code=${code} signal=${signal || ''}`.trim();
                }
            });

            const start = Date.now();
            while (Date.now() - start < BACKEND_START_TIMEOUT_MS) {
                if (await _gatewayHealthy()) {
                    return { ok: true, reused: false, started: true };
                }
                if (proc.exitCode !== null) break;
                await new Promise((r) => setTimeout(r, BACKEND_POLL_INTERVAL_MS));
            }
            backendLastError = `网关启动超时或异常退出: ${GATEWAY_BASE}`;
            return { ok: false, error: backendLastError, logTail: backendLastLogTail };
        } catch (e) {
            backendLastError = `拉起后端失败: ${e && e.message ? e.message : String(e)}`;
            return { ok: false, error: backendLastError };
        }
    })().finally(() => { backendStartPromise = null; }); // 每条路都要清:不清的话「重试」永远拿到上一次的失败
    return backendStartPromise;
}

function backendStatusSnapshot() {
    return {
        baseUrl: GATEWAY_BASE,
        managed: managedBackendOwned,
        pid: managedBackendProcess && managedBackendProcess.pid ? managedBackendProcess.pid : null,
        lastError: backendLastError || '',
        logTail: backendLastLogTail || '',
    };
}

function _isValidPerceptionBase64(data) {
    return typeof data === 'string' && data.length > 0 && data.length <= MAX_PERCEPTION_PAYLOAD_SIZE;
}

// 覆盖层几何：透明模式=整块主屏；basic 模式=右下角不透明小窗（不遮桌面）。
// setOverlayPhase 的重定位也复用这里，保证两处几何永远一致。
function _overlayBounds() {
    let b = { x: 0, y: 0, width: 1920, height: 1080 };
    try {
        b = screen.getPrimaryDisplay().bounds;
    } catch (e) { /* app 未就绪时兜底；实际调用都在 whenReady 后 */ }
    if (BASIC_MODE) {
        // 不透明窗口若还整屏覆盖会把桌面全挡死，故收缩为右下角挂件尺寸。
        const W = Math.min(460, b.width), H = Math.min(280, b.height);
        return { x: b.x + b.width - W - 16, y: b.y + b.height - H - 16, width: W, height: H };
    }
    return b;
}

function createWindow() {
    // ── 覆盖层尺寸：用主显示器实际 bounds，而非 fullscreen:true ──
    // 关键修复（「唤不起来/打不开」根因之一）：在 Windows 上 transparent:true 与
    // fullscreen:true 同时开启极易出问题——尤其笔记本双显卡/混合输出，OS 独占全屏与
    // 透明合成冲突，窗口经常【全黑】或【根本不显示】。改成「无边框 + 覆盖整块屏幕 bounds」
    // 的覆盖层（视觉上等同全屏，但不触发 OS 独占全屏），是透明置顶覆盖层的稳健做法。
    const bounds = _overlayBounds();

    mainWindow = new BrowserWindow({
        x: bounds.x,
        y: bounds.y,
        width: bounds.width,
        height: bounds.height,
        icon: ICON_PATH,
        frame: false,
        // 第三级降级根因：透明窗口在部分无独显 Windows 上连纯软件渲染都撑不住
        //（DWM 分层窗口路径本身出问题）。BASIC 模式改用不透明窗口 —— 三态覆盖层
        // 功能全部保留，只丢"透明特效"这一层，绝不因此放弃整个桌面壳。
        transparent: !BASIC_MODE,
        alwaysOnTop: true,
        fullscreen: false,          // 见上：不用 OS 独占全屏，改用 bounds 覆盖
        skipTaskbar: true,
        hasShadow: BASIC_MODE,
        resizable: false,
        movable: false,
        closable: true,
        focusable: true,
        show: false,
        backgroundColor: BASIC_MODE ? '#0b0d14' : '#00000000',
        webPreferences: {
            nodeIntegration: false,
            contextIsolation: true,
            preload: path.join(__dirname, 'preload.js'),
            webSecurity: true,
            allowRunningInsecureContent: false,
            experimentalFeatures: false,
            // 覆盖层也直连网关的 /ws/desktop-presence(连上即有一份快照、断了自己回来),
            // 地址与面板窗口同一个出处(GATEWAY_BASE),由 preload 转交成 window.galaxyShell.base。
            // 以前覆盖层只靠 IPC 推送:那条路没有快照,端口一被占就整条是死的。
            additionalArguments: [`--galaxy-base=${GATEWAY_BASE}`],
        }
    });

    mainWindow.loadFile(path.join(__dirname, 'renderer', 'index.html'));

    // ── 加固「窗口一定看得见」──
    // 历史问题：窗口只在 ready-to-show 里 show()。若渲染层加载异常导致该事件未如期
    // 触发，窗口就永远不显示 → 用户「唤不起来/打不开」。现在多重保险：
    //  1) ready-to-show / did-finish-load 任一触发即显示并定位；
    //  2) 兜底定时器：1.5s 后无论如何强制显示（绝不把外壳卡在不可见状态）；
    //  3) did-fail-load 打日志到 logs/electron.log，便于定位根因。
    let _shown = false;
    const _showOverlay = () => {
        if (_shown || !mainWindow || mainWindow.isDestroyed()) return;
        _shown = true;
        try {
            // 覆盖整块主屏（DIP 坐标），并置于最顶层、全工作区可见。
            mainWindow.setBounds(bounds);
            mainWindow.show();
            mainWindow.setAlwaysOnTop(true, 'screen-saver');
            try { mainWindow.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true }); } catch (e) {}
            // 始终鼠标穿透：覆盖层绝不接管鼠标，随时能操作桌面。
            mainWindow.setIgnoreMouseEvents(true, { forward: true });
            _overlayAwake = true;   // 启动即显示第一态 → 视为已唤醒（与可见状态一致）
        } catch (e) { console.error('[Main] 显示覆盖层失败:', e && e.message); }
        // 渲染层默认 silent(0.05) → 启动即显示第一态暖香槟辉光，无需任何「splash」。
        // 完整三态由后端 presence 事件 / 唤醒快捷键驱动，连贯过渡、不切割。
    };
    mainWindow.once('ready-to-show', _showOverlay);
    mainWindow.webContents.once('did-finish-load', _showOverlay);
    setTimeout(_showOverlay, 1500);   // 兜底：无论如何 1.5s 内显示
    mainWindow.webContents.on('did-fail-load', (_e, code, desc, url) => {
        console.error(`[Main] 覆盖层 did-fail-load code=${code} desc=${desc} url=${url}`);
        _showOverlay();   // 即便加载失败也显示窗口（DOM 兜底视觉仍可见），不让外壳消失
    });
    mainWindow.webContents.on('console-message', (_e, _lvl, message, line, sourceId) =>
        console.log(`[Overlay:renderer] ${message} (${sourceId}:${line})`));

    // 窗口级 F12/F10 兜底(第二层):globalShortcut 是 OS 级钩子，理论上不管哪个
    // 窗口聚焦都该生效——但在虚拟机/远程桌面/浏览器全屏等环境下，F12 常常在到达
    // Electron 之前就被上一层(RDP 客户端、noVNC、宿主机)截走，globalShortcut
    // 永远收不到按键，注册本身却显示"成功"，用户看不到任何报错。mainWindow
    // (三态覆盖层)几乎全程常驻显示且 focusable，只要它恰好持有键盘焦点，这里
    // 就能兜底截到按键。同时放宽匹配(key 或 code 任一命中)，兼容部分远程输入法/
    // 虚拟键盘只回报 code 不回报 key 的情况。F10 作为 F12 之外的第二候选键——
    // 真机反馈过"不管怎么点 F12 都没用"(远程桌面/虚拟机场景下 F12 在到达应用
    // 前就被截获，正是本注释描述的已知问题)，F10 在这类环境里更少被上一层拦
    // 截，两个键都认，命中任一个即可。
    mainWindow.webContents.on('before-input-event', (event, input) => {
        if (input.type === 'keyDown' &&
            (input.key === 'F12' || input.code === 'F12' || input.key === 'F10' || input.code === 'F10')) {
            event.preventDefault();
            togglePanel();
        }
    });

    mainWindow.on('closed', () => {
        mainWindow = null;
    });

    mainWindow.on('resize', () => {
        if (mainWindow) {
            const [w, h] = mainWindow.getSize();
            mainWindow.webContents.send('window-resize', { width: w, height: h });
        }
    });

    return mainWindow;
}

app.whenReady().then(async () => {
    // 未取得单实例锁的后来者：什么都不做，等待 app.quit() 收尾，
    // 避免它创建窗口或去争抢已被占用的 IPC 端口。
    if (!gotSingleInstanceLock) return;

    // 解析感知授权（首次弹框 → 持久化；env 可强制覆盖）。在创建窗口/放行权限前确定。
    await resolvePerceptionConsent();

    // 统一 CSP：开发/生产分别约束，避免 renderer 无 CSP 或 unsafe-eval 警告。
    try {
        const { session } = require('electron');
        const devCsp = [
            "default-src 'self'",
            "script-src 'self'",
            "style-src 'self' 'unsafe-inline'",
            `connect-src 'self' ${GATEWAY_BASE} ws://localhost:${GATEWAY_PORT} ws://127.0.0.1:${GATEWAY_PORT} http://localhost:* ws://localhost:*`,
            "img-src 'self' data: blob:",
            "font-src 'self' data:",
            "media-src 'self' blob:",
            "object-src 'none'",
            "base-uri 'none'",
            "frame-ancestors 'none'",
        ].join('; ');
        const prodCsp = [
            "default-src 'self'",
            "script-src 'self'",
            "style-src 'self' 'unsafe-inline'",
            `connect-src 'self' ${GATEWAY_BASE} ws://localhost:${GATEWAY_PORT} ws://127.0.0.1:${GATEWAY_PORT}`,
            "img-src 'self' data: blob:",
            "font-src 'self' data:",
            "media-src 'self' blob:",
            "object-src 'none'",
            "base-uri 'none'",
            "frame-ancestors 'none'",
        ].join('; ');
        session.defaultSession.webRequest.onHeadersReceived((details, callback) => {
            const headers = details.responseHeaders || {};
            headers['Content-Security-Policy'] = [app.isPackaged ? prodCsp : devCsp];
            callback({ responseHeaders: headers });
        });

        // 给发往本机网关的请求统一带上 Bearer 令牌。
        //
        // 为什么放在这里而不是逐个 fetch 改：渲染进程里 api.ts 与多个 hooks 各自
        // 直接 fetch（useModelCatalog / usePanelData / …），逐个加就是"改一处漏一处"
        // ——而漏掉的那个会在鉴权开启后静默 401，表现成"面板某一块空白"。
        // 这里是所有请求的必经之地，一处注入，漏不掉。
        //
        // 鉴权默认已改为开启（见 core/auth.py），面板与网关同机，直接读本机自签
        // 令牌即可；用户显式配了 GALAXY_API_TOKEN 就以它为准。
        session.defaultSession.webRequest.onBeforeSendHeaders((details, callback) => {
            try {
                const token = resolveLocalApiToken();
                if (token && isLocalGatewayUrl(details.url)) {
                    details.requestHeaders['Authorization'] = `Bearer ${token}`;
                }
            } catch (e) {
                // 拿不到令牌不该阻断请求 —— 让它照常发出去，由网关回 401，
                // 面板据此提示，而不是这里静默吞掉整个请求。
                console.warn('[Main] 注入 API 令牌失败:', e && e.message);
            }
            callback({ requestHeaders: details.requestHeaders });
        });
    } catch (e) {
        console.warn('[Main] 设置 CSP 失败:', e && e.message);
    }

    // 媒体权限：Electron 默认拒绝 getUserMedia。授权后放行摄像头/麦克风/屏幕权限。
    try {
        const { session } = require('electron');
        session.defaultSession.setPermissionRequestHandler((wc, permission, callback) => {
            const mediaPerms = ['media', 'audioCapture', 'videoCapture', 'display-capture'];
            if (perceptionEnabled && mediaPerms.includes(permission)) {
                return callback(true);
            }
            return callback(false);
        });
    } catch (e) {
        console.warn('[Main] 设置媒体权限处理器失败:', e && e.message);
    }

    // 屏幕采集：让渲染层 perception-capture.js 的 getDisplayMedia 自动拿到【主屏】，
    // 不弹来源选择器（第一态连续屏幕采集要无人值守、免交互）。仅在授权时放行。
    try {
        const { session, desktopCapturer } = require('electron');
        session.defaultSession.setDisplayMediaRequestHandler((request, callback) => {
            if (!perceptionEnabled) { return callback(); }   // 未授权：取消
            desktopCapturer.getSources({ types: ['screen'] }).then((sources) => {
                if (sources && sources.length) {
                    callback({ video: sources[0] });          // 自动选第一个屏幕，无 UI
                } else {
                    callback();
                }
            }).catch(() => callback());
        }, { useSystemPicker: false });
    } catch (e) {
        console.warn('[Main] 设置屏幕采集处理器失败（旧版 Electron 可忽略）:', e && e.message);
    }

    const gatewayReady = await ensureGatewayOnline(true);

    // 先把窗口建起来,再提示 —— 顺序不能反。
    // 原先是 `await dialog.showMessageBox(...)` 挡在 createWindow() 前面:
    // 那个模态框要等用户点掉才 resolve,没人点(比如覆盖层还没显示、用户压根
    // 没看见它)就永远卡在这儿,三态覆盖层一个窗口都建不出来。
    // 网关没就绪是**可降级**状态,不该连壳都不给。
    createWindow();
    // 灵动岛的「已复制」：剪贴板一变，只告诉覆盖层是哪一类（原文不出主进程，见 clipboard_watch.js）
    stopClipboardWatch = watchClipboard(clipboard, (msg) => {
        if (mainWindow && !mainWindow.isDestroyed()) mainWindow.webContents.send('galaxy:clipboard', msg);
    });

    if (!gatewayReady.ok) {
        console.error('[Main] 网关不可达:', gatewayReady.error || `${GATEWAY_BASE} not ready`);
        dialog.showMessageBox({
            type: 'warning',
            title: 'Galaxy 网关未就绪',
            message: '后端网关未成功连接',
            detail:
                `${gatewayReady.error || `无法连接 ${GATEWAY_BASE}`}\n\n` +
                '你可以在设置页点击“重试启动网关”再次尝试，并检查 logs/gateway.log。',
        }).catch(() => {});
    }

    // ── IPC HTTP 接收端 ──
    // Python 后端 POST /ipc/presence-state → 转发到前端 via ipcMain
    try {
        const http = require('http');
        ipcHttpServer = http.createServer((req, res) => {
            // 托盘/外部触发：打开面板 或 唤醒覆盖层 —— 不依赖全局快捷键（F12 常被占用）。
            // 让系统托盘菜单可以可靠地打开面板，即使所有快捷键都注册失败。
            if (req.method === 'POST' && req.url === '/ipc/toggle-panel') {
                try { togglePanel(); } catch (e) { /* ignore */ }
                res.writeHead(200, { 'Content-Type': 'application/json' });
                res.end('{"success": true, "action": "toggle-panel"}');
                return;
            }
            // /ipc/wake = 始终【显示】覆盖层（幂等，永不隐藏）——托盘「Wake Overlay」走这条，
            // 保证「按了就一定看得见」，不会因 toggle 把已显示的外壳反而藏起来。
            if (req.method === 'POST' && req.url === '/ipc/wake') {
                try { setOverlayPhase(true); } catch (e) { /* ignore */ }
                res.writeHead(200, { 'Content-Type': 'application/json' });
                res.end('{"success": true, "action": "wake"}');
                return;
            }
            // /ipc/toggle-overlay = 显示/隐藏切换（供快捷键用）。
            if (req.method === 'POST' && req.url === '/ipc/toggle-overlay') {
                try { toggleOverlayWake(); } catch (e) { /* ignore */ }
                res.writeHead(200, { 'Content-Type': 'application/json' });
                res.end('{"success": true, "action": "toggle-overlay"}');
                return;
            }
            // /ipc/hide-overlay = 始终【隐藏】覆盖层（幂等,永不显示）。
            // 补齐"放下"的托盘兜底——此前托盘只有 Wake(显示),没有对应的隐藏入口；
            // 若 Ctrl+Alt+H 等隐藏快捷键在用户机器上被占用而注册失败,此前完全没有
            // 办法把已唤醒的覆盖层收起去,只能靠可能失灵的快捷键(用户反馈"放下也
            // 没有完全注册"的直接根因)。
            if (req.method === 'POST' && req.url === '/ipc/hide-overlay') {
                try { setOverlayPhase(false); } catch (e) { /* ignore */ }
                res.writeHead(200, { 'Content-Type': 'application/json' });
                res.end('{"success": true, "action": "hide-overlay"}');
                return;
            }
            if (req.method === 'POST' && req.url === '/ipc/presence-state') {
                let body = '';
                req.on('data', chunk => body += chunk);
                req.on('end', () => {
                    try {
                        const data = JSON.parse(body);
                        const payload = data.payload || data;
                        // 转发到主窗口
                        if (mainWindow && !mainWindow.isDestroyed()) {
                            mainWindow.webContents.send('presence-state', payload);
                        }
                        // 转发到 Panel 窗口
                        if (panelWindow && !panelWindow.isDestroyed()) {
                            panelWindow.webContents.send('presence-state', payload);
                        }
                        res.writeHead(200, { 'Content-Type': 'application/json' });
                        res.end(JSON.stringify({ success: true, via: 'ipc' }));
                    } catch (e) {
                        res.writeHead(400);
                        res.end('{"error": "invalid json"}');
                    }
                });
            } else {
                res.writeHead(404);
                res.end('{"error": "not found"}');
            }
        });
        // listen 的错误是异步 'error' 事件，try/catch 捕获不到。
        // 缺少该处理器时，EADDRINUSE（端口被占用 / 已有实例 / inspector）
        // 会变成未捕获异常，直接弹出 "A JavaScript error occurred in the
        // main process" 并杀死主进程 —— 导致桌面覆盖层（唤醒）和 F12 面板
        // 全部失效。这里降级为告警，IPC 接收端不可用不影响窗口与快捷键。
        ipcHttpServer.on('error', (err) => {
            if (err && err.code === 'EADDRINUSE') {
                console.warn(`[IPC] Port ${IPC_HTTP_PORT} already in use — presence push disabled. ` +
                    `Set GALAXY_IPC_PORT to use a different port. App continues running.`);
            } else {
                console.warn('[IPC] HTTP receiver error:', err);
            }
            ipcHttpServer = null;
        });
        ipcHttpServer.listen(IPC_HTTP_PORT, '127.0.0.1', () => {
            console.log(`[IPC] HTTP receiver on localhost:${IPC_HTTP_PORT}`);
        });
    } catch (err) {
        console.warn('[IPC] Failed to start HTTP receiver:', err);
    }

    // 系统托盘已改由 Python 启动器 (unified_launcher.start_system_tray) 在其自身进程
    // 内常驻启动，与 Electron 解耦 —— 避免 Electron 崩溃/重启把右下角托盘图标带没，
    // 也避免与 Python 侧重复启动出现两个托盘图标。此处不再 spawn。

    // Toggle AI Control Panel (Colorless Lens)
    // 根因(真机反复反馈"F12/F10 都没用"):globalShortcut.register('F12') 可能
    // 返回 true(Electron 以为占到了 F12),但按键实际被浏览器开发者工具/输入法/
    // 虚拟机在到达 Electron 前就截走——注册"成功"却永不触发。此时后面的候选键
    // (如 Ctrl+Shift+P)其实也注册上了,但用户不知道、只会一直按已经失灵的 F12。
    // 覆盖层自己的 before-input-event 兜底也帮不上:它是点击穿透窗口,几乎从不
    // 持有键盘焦点。
    // 故这里:①候选键里放几个浏览器/VM 很少抢的组合键;②注册后【把真正生效的
    // 快捷键用系统通知告诉用户】,不再让用户对着失灵的 F12 猜。
    // 顺序即优先级:组合键更可靠、排在功能键前,让"首个生效键"尽量是可靠的那个。
    const PANEL_SHORTCUTS = [
        'CommandOrControl+Shift+P', 'CommandOrControl+Alt+P',
        'CommandOrControl+Shift+G', 'CommandOrControl+Alt+G',
        'F12', 'F10', 'F9', 'F8',
        'CommandOrControl+F12', 'Alt+F12',
    ];
    const registeredShortcuts = PANEL_SHORTCUTS.filter((accel) => {
        try {
            return globalShortcut.register(accel, () => togglePanel());
        } catch (e) {
            return false;
        }
    });

    // 把真正生效的快捷键（或"全部失败→用托盘"）用一条系统通知明确告诉用户。
    // 用 Notification 而非模态 dialog:非阻塞、不打断,但保证用户看得见——这才是
    // "F12 为什么不行"的正解:用户终于知道该按哪个键(或点托盘)。
    const _notifyShortcut = () => {
        try {
            const { Notification } = require('electron');
            if (!Notification || !Notification.isSupported()) return;
            const body = registeredShortcuts.length
                ? `打开/收起控制面板：${registeredShortcuts[0]}` +
                  (registeredShortcuts.length > 1 ? `（或 ${registeredShortcuts.slice(1, 3).join(' / ')}）` : '') +
                  '，也可点系统托盘图标。'
                : '快捷键都被占用；请点右下角系统托盘的 Galaxy 图标打开控制面板。';
            new Notification({ title: 'Galaxy 控制面板', body, icon: ICON_PATH, silent: true }).show();
        } catch (e) { /* 通知不可用时忽略 */ }
    };

    if (registeredShortcuts.length === 0) {
        console.warn('[Main] 面板快捷键全部注册失败，可能被系统或其他应用占用');
    } else {
        console.log(`[Main] 面板快捷键已注册(首选 ${registeredShortcuts[0]}): ${registeredShortcuts.join(', ')}`);
    }
    _notifyShortcut();

    // ── 三态覆盖层「唤醒/隐藏」全局快捷键 ──
    // 之前没有任何唤醒快捷键被真正注册（启动横幅写的 Ctrl+Space 是假的），而且
    // Ctrl+Space 在中文 Windows 会被输入法抢去切换中英文 → 用户「按不开」。
    // 这里注册一组【不与输入法/系统冲突】的候选键，任一成功即可唤出覆盖层。
    const WAKE_SHORTCUTS = [
        'CommandOrControl+Alt+Space', 'CommandOrControl+Shift+Space',
        'CommandOrControl+Alt+G', 'CommandOrControl+Shift+G',
    ];
    const wakeRegistered = WAKE_SHORTCUTS.filter((accel) => {
        try { return globalShortcut.register(accel, () => toggleOverlayWake()); }
        catch (e) { return false; }
    });
    const HIDE_SHORTCUTS = ['CommandOrControl+Alt+H', 'CommandOrControl+Shift+H'];
    HIDE_SHORTCUTS.forEach((accel) => {
        try { globalShortcut.register(accel, () => setOverlayPhase(false)); } catch (e) { /* ignore */ }
    });
    console.log('[Main] 覆盖层唤醒快捷键: ' + (wakeRegistered.join(', ') || '(全部注册失败)'));

    app.on('browser-window-created', (event, window) => {
        if (mainWindow) {
            mainWindow.setAlwaysOnTop(true, 'screen-saver');
        }
    });

    // ── 面板真实数据轮询 ──
    // 控制面板的数据契约(usePanelData)走 IPC 'presence-state'。这里定期从网关拉取
    // 真实聚合数据 /api/v1/panel/feed(MCP/Skills/OpenClawd/LLM路由/统一记忆)并推给
    // 面板窗口 —— 无需重建前端 bundle，面板即显示真实状态而非写死的占位数据。
    setInterval(async () => {
        if (!panelWindow || panelWindow.isDestroyed() || !panelWindow.isVisible()) return;
        try {
            const url = `${GATEWAY_BASE}/api/v1/panel/feed`;
            const resp = await fetch(url, withLocalAuth(url, {}));
            if (!resp.ok) return;
            const data = await resp.json();
            const feed = data && data.feed;
            if (feed && Object.keys(feed).length) {
                panelWindow.webContents.send('presence-state', feed);
            }
        } catch (e) { /* 网关未就绪等，静默重试下一轮 */ }
    // 推代替拉:面板数据主通道已改为后端 WS 推送(state_event 防抖触发整份 feed,
    // 事件→UI 毫秒级)。本轮询降频为【断线兜底对账】,30s 一次足够。
    }, 30000);
});

// ═══════════════════════════════════════════
// AI Control Panel — Colorless Lens
// ═══════════════════════════════════════════

function createPanelWindow() {
    const fs = require('fs');
    // 优先加载 Vite 构建产物 (dist/)。renderer/panel/index.html 现在是构建
    // 入口（指向 src/main.tsx），不能直接被浏览器/Electron 当页面加载。
    // 只认构建产物。**没有"回退到源码入口"这条路。**
    //
    // 这里原先在 dist/ 缺失时回退到 renderer/panel/index.html。那是 Vite 的
    // 构建入口(指向 src/main.ts),用 file:// 加载它只会得到一个空页面 ——
    // 而面板窗口是 transparent 的,于是表现为「F12 按了没反应」,还不报错。
    // 一条注定白屏的回退路,比直接说"产物不在"有害。
    const panelPath = path.join(__dirname, 'renderer', 'panel', 'dist', 'index.html');
    if (!fs.existsSync(panelPath)) {
        console.error('[Panel] 构建产物不存在: ' + panelPath);
        console.error('[Panel] 修法: cd electron/renderer/panel && npm ci && npm run build');
        return null;
    }

    if (panelWindow) return panelWindow;

    // 面板是一整张固定尺寸的画布（renderer/panel_stage.js），窗口只决定把它放多大 ——
    // 宽高比锁死，拖哪条边、哪个角都是整张等比变，里面不重新排版（所有者：「像面团一样」）。
    const workArea = screen.getPrimaryDisplay().workAreaSize;
    const first = PanelStage.initialSize(workArea);
    const lim = PanelStage.limits(workArea);
    panelWindow = new BrowserWindow({
        width: first.width,
        height: first.height,
        minWidth: lim.minWidth,
        minHeight: lim.minHeight,
        maxWidth: lim.maxWidth,
        maxHeight: lim.maxHeight,
        icon: ICON_PATH,
        frame: false,
        transparent: true,
        alwaysOnTop: true,
        fullscreen: false,
        fullscreenable: false,
        maximizable: false,
        skipTaskbar: false,
        // 透明窗口的系统阴影按**窗口矩形**画，不跟着面板的圆角走 —— 圆角外面就多出四个方角。
        // 面板自己的圆角在 hud.css 的 .shell 上；canvas 底在桌面外壳里已改成透明
        // （index.html 的 data-shell），窗口的形状完全由 .shell 决定。
        hasShadow: false,
        // 不要 Windows 的粗边框（WS_THICKFRAME / WS_CAPTION）。带着它，Windows 11 会沿**窗口矩形**
        // 描一圈 1 像素的系统边、再按矩形倒系统圆角 —— 面板自己的圆角外面就露出一圈方的白边，
        // 四个角上最明显（所有者：「4 个角还是有那种矩形的白边」）。页面这边早已透明、按圆角裁过，
        // 剩下的就是这一圈系统画的边。
        thickFrame: false,
        // 没有粗边框，系统也就不替它拉伸；拉伸由面板边角上的手柄发起、这里按光标等比改大小
        // （见下面的 panel:resize-*）。平时锁着，拖的那一会儿才放开。
        resizable: false,
        movable: true,
        closable: true,
        focusable: true,
        show: false,
        backgroundColor: '#00000000',
        webPreferences: {
            nodeIntegration: false,
            contextIsolation: true,
            preload: path.join(__dirname, 'preload.js'),
            webSecurity: true,
            // 网关地址随进程参数进渲染层。**必须是同步能拿到的** —— 面板一挂载
            // 就起 WebSocket,而 ipcRenderer.invoke 是异步的,socket 会先拿着空
            // 地址连一遍、失败、退避,然后才等到真地址。
            //
            // 地址仍然只在这里推导一次(GATEWAY_BASE),preload 只是转交 ——
            // 让 preload 自己从 env 拼一遍的话,同一个事实就有两处定义了。
            additionalArguments: [`--galaxy-base=${GATEWAY_BASE}`],
        }
    });

    // 窗口的外形交给系统裁：画布的圆角矩形以外不是窗口的一部分（不画、不接鼠标）。
    // 所有者在 Windows 上拍到窗口矩形是白的、方角，面板圆角落在里面、上沿还露一条白带 —— 那台机器上
    // 透明没生效，页面这边把圆角外弄得再透明也没用。外形跟着每一次改大小重算（PanelStage.shapeRects）。
    shapePanel();
    panelWindow.on('resize', shapePanel);

    panelWindow.loadFile(panelPath);

    // ── 面板加载诊断 + 可见兜底 ──
    // 历史问题：面板窗口 transparent，一旦渲染失败(如 Vite 产物带 crossorigin 在
    // file:// 被 CORS 拦截 → React 不挂载)，窗口全透明=不可见，用户以为「F12 打不开」。
    // 现在：把渲染层日志/加载失败打到 logs/electron.log，并在彻底加载失败时回退到一张
    // 不透明的提示页，保证窗口「看得见」而不是一片空白。
    const wc = panelWindow.webContents;
    // 窗口级 F12/F10 兜底:globalShortcut 在部分环境会被 OS/其它应用/输入法吞掉
    // (用户反复反馈「F12 唤不出也关不掉」，多半是远程桌面/虚拟机场景)。当
    // 【面板窗口本身聚焦】时,直接在这里拦 F12/F10 keydown → togglePanel,并
    // preventDefault 阻止 F12 打开 DevTools。这样至少「面板已开时按 F12/F10
    // 关闭」永远有效,与 globalShortcut 双保险。
    wc.on('before-input-event', (event, input) => {
        if (input.type === 'keyDown' &&
            (input.key === 'F12' || input.code === 'F12' || input.key === 'F10' || input.code === 'F10')) {
            event.preventDefault();
            togglePanel();
        }
    });
    wc.on('did-finish-load', () => console.log('[Panel] did-finish-load:', panelPath));
    wc.on('did-fail-load', (_e, code, desc, url) => {
        console.error(`[Panel] did-fail-load code=${code} desc=${desc} url=${url}`);
        try {
            panelWindow.setBackgroundColor('#11131c');
            panelWindow.loadURL('data:text/html;charset=utf-8,' + encodeURIComponent(
                '<body style="margin:0;background:#11131c;color:#eaf6ff;font-family:Segoe UI,system-ui;' +
                'display:flex;align-items:center;justify-content:center;height:100vh;text-align:center">' +
                '<div><h2>Galaxy 控制面板加载失败</h2>' +
                '<p style="opacity:.7">请重建面板：cd electron/renderer/panel &amp;&amp; npm ci &amp;&amp; npm run build<br>' +
                '详情见 logs/electron.log</p></div></body>'));
        } catch (e) { /* ignore */ }
    });
    wc.on('render-process-gone', (_e, details) =>
        console.error('[Panel] render-process-gone:', JSON.stringify(details)));
    wc.on('console-message', (_e, level, message, line, sourceId) =>
        console.log(`[Panel:renderer] ${message} (${sourceId}:${line})`));

    panelWindow.on('closed', () => {
        endPanelResize();
        panelWindow = null;
        isPanelVisible = false;
    });
    // 拖着拖着窗口没了焦点 / 被收起（松手那一下没传回来）—— 不能让它一直跟着光标变。
    panelWindow.on('blur', endPanelResize);
    panelWindow.on('hide', endPanelResize);

    return panelWindow;
}

// 窗口外形 = 画布的圆角矩形（见 createPanelWindow 里的说明）。macOS 没有这个接口，那边透明窗口一向可靠。
function shapePanel() {
    if (!panelWindow || panelWindow.isDestroyed() || typeof panelWindow.setShape !== 'function') return;
    if (process.platform === 'darwin') return;
    const [width, height] = panelWindow.getContentSize();
    try {
        panelWindow.setShape(PanelStage.shapeRects({ width, height }));
    } catch (e) {
        console.error('[Panel] setShape failed:', e && e.message);
    }
}

// ── 面板拉伸：按住边角时开始，松手时结束，中间每一帧按光标位置等比改窗口大小 ──
// 光标位置在这里读（屏幕坐标），不用渲染层传过来的 —— 页面是缩放过的，它那边的坐标跟着在变。
let _panelResize = null;
function endPanelResize() {
    if (!_panelResize) return;
    clearInterval(_panelResize.timer);
    _panelResize = null;
    if (panelWindow && !panelWindow.isDestroyed()) panelWindow.setResizable(false);
}
ipcMain.on('panel:resize-begin', (event, edge) => {
    if (!panelWindow || panelWindow.isDestroyed() || event.sender !== panelWindow.webContents) return;
    if (!PanelStage.EDGES.includes(edge)) return;
    endPanelResize();
    const start = panelWindow.getBounds();
    // 锁着（resizable: false）时窗口大小被钉在当前尺寸上，setBounds 改不动 —— 拖的这一会儿放开。
    panelWindow.setResizable(true);
    const lim = PanelStage.limits(screen.getDisplayMatching(start).workArea);
    const p0 = screen.getCursorScreenPoint();
    const timer = setInterval(() => {
        if (!panelWindow || panelWindow.isDestroyed()) return endPanelResize();
        const p = screen.getCursorScreenPoint();
        panelWindow.setBounds(PanelStage.resizeBounds(start, edge, p.x - p0.x, p.y - p0.y, lim));
    }, 16);
    _panelResize = { timer };
});
ipcMain.on('panel:resize-end', (event) => {
    if (panelWindow && !panelWindow.isDestroyed() && event.sender === panelWindow.webContents) endPanelResize();
});

// ── 三态覆盖层手动唤醒/隐藏 ──
// 「唤醒」= 把 AI 这一整套三态外壳显示出来，停在【第一态(silent 三条边的紫调氛围光)】。
// 三态(silent→liminal→manifest)之间的切换由后端 DesktopPresenceRuntime 按 AI 的【实际
// 活动】自行驱动(待机=silent / 思考=liminal / 执行=manifest)，唤醒不强制跳到某个具体态。
// 早期错误：曾把唤醒强制设成 0.92(manifest 透明执行) → 一按唤醒几乎全透明，像「换不醒」；
// 又曾强制设成 0.60(liminal) → 等于硬切第二态。二者都不对：唤醒只该显示外壳、停第一态。
// 「隐藏」= 收起整套外壳(隐藏窗口)。
let _overlayAwake = false;
function setOverlayPhase(awake) {
    if (!mainWindow || mainWindow.isDestroyed()) return;
    _overlayAwake = awake;
    try {
        // 始终保持鼠标穿透(forward)：覆盖层是全屏透明窗口，绝不接管鼠标，保证随时能操作桌面。
        mainWindow.setIgnoreMouseEvents(true, { forward: true });
        if (awake) {
            // 停在第一态(边缘氛围光)；不强制后续态，交给后端按 AI 实际活动驱动 1→2→3。
            try {
                mainWindow.webContents.send('presence-state', {
                    phase: 'silent', depth_factor: 0.05, intent: 'manual_wake',
                    speaking: false, source: 'hotkey',
                });
            } catch (e) { /* ignore */ }
            // 幂等地「显示并置顶」：重定位到主屏 bounds（防止被移到屏外）、显示、全工作区可见、
            // 顶到 screen-saver 层。即使本来就可见，再调用一次也只是确保它在最前、看得见。
            try {
                // 复用 _overlayBounds()：basic(不透明)模式是右下角小窗，不能在唤醒时
                // 被错误地拉成整屏不透明把桌面全挡死。
                mainWindow.setBounds(_overlayBounds());
            } catch (e) { /* ignore */ }
            mainWindow.show();
            mainWindow.setAlwaysOnTop(true, 'screen-saver');
            try { mainWindow.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true }); } catch (e) {}
            mainWindow.moveTop();
        } else {
            mainWindow.hide();   // 隐藏整套外壳
        }
    } catch (e) { /* ignore */ }
    console.log('[Overlay] ' + (awake
        ? '已唤醒(第一态 边缘氛围光；三态随 AI 实际活动自行切换)'
        : '已隐藏(收起外壳)'));
}
function toggleOverlayWake() {
    setOverlayPhase(!_overlayAwake);
}

function togglePanel() {
    if (panelWindow && !panelWindow.isDestroyed()) {
        if (panelWindow.isVisible()) {
            panelWindow.hide();
            isPanelVisible = false;
            console.log('[Panel] Hidden (F12)');
        } else {
            panelWindow.show();
            panelWindow.focus();
            isPanelVisible = true;
            console.log('[Panel] Shown (F12)');
        }
        return;
    }

    // 创建 Panel 窗口（复用 createPanelWindow）
    const win = createPanelWindow();
    if (win) {
        win.show();
        win.focus();
        isPanelVisible = true;
        console.log('[Panel] Created & Shown (F12)');
    } else {
        // 修复:createPanelWindow() 找不到面板构建产物时返回 null，之前这里
        // 什么反馈都没有——用户按 F12/走托盘，看起来"完全没反应"，只有翻
        // logs/electron.log 才能看到那行"panel build not found"。现在弹一个
        // 看得见的提示，不再是纯粹的静默失败。
        console.error('[Panel] 面板窗口创建失败(构建产物缺失或加载异常)');
        try {
            dialog.showMessageBox({
                type: 'error',
                title: 'Galaxy 控制面板',
                message: '面板打不开',
                detail: '面板构建产物缺失或加载失败。请在 electron/renderer/panel 目录下运行：\n' +
                    'npm install && npm run build\n然后重启应用。详情见 logs/electron.log。',
            });
        } catch (e) { /* 忽略弹窗失败 */ }
    }
}

app.on('window-all-closed', () => {
    app.quit();
});

app.on('will-quit', () => {
    if (stopClipboardWatch) stopClipboardWatch();
    // 关闭 IPC HTTP 服务器
    if (ipcHttpServer) {
        ipcHttpServer.close();
        console.log('[IPC] HTTP receiver stopped');
    }
    if (managedBackendOwned && managedBackendProcess && managedBackendProcess.exitCode === null) {
        try {
            managedBackendProcess.kill('SIGTERM');
        } catch (_e) {}
    }
    globalShortcut.unregisterAll();
});

app.on('activate', () => {
    if (mainWindow === null) {
        createWindow();
    }
});

// IPC handlers
ipcMain.handle('get-window-size', () => {
    if (mainWindow) {
        const [w, h] = mainWindow.getSize();
        return { width: w, height: h };
    }
    return { width: 1920, height: 1080 };
});

ipcMain.handle('galaxy:get-backend-url', () => GATEWAY_BASE);

ipcMain.handle('galaxy:get-backend-status', async () => {
    const healthy = await _gatewayHealthy();
    return { ok: true, healthy, ...backendStatusSnapshot() };
});

ipcMain.handle('galaxy:start-backend', async () => {
    const res = await ensureGatewayOnline(true);
    return { ...res, ...backendStatusSnapshot() };
});

const _RUNTIME_BRIDGE_SCRIPT = `
import json, sys
from core import container_runtime as cr
action = sys.argv[1] if len(sys.argv) > 1 else "status"
payload = {}
if len(sys.argv) > 2:
    try:
        payload = json.loads(sys.argv[2])
    except Exception:
        payload = {}
if action == "status":
    out = cr.inspect_runtime_state()
elif action == "test":
    out = cr.test_runtime(str(payload.get("runtime", "")))
elif action == "save":
    out = cr.set_runtime_choice(str(payload.get("runtime", "")), source="electron-panel")
else:
    out = {"ok": False, "error": f"unknown action: {action}"}
print(json.dumps(out, ensure_ascii=False))
`;
function _runRuntimeBridge(action, payload = {}) {
    const py = _pythonExec();
    const out = spawnSync(py, ['-c', _RUNTIME_BRIDGE_SCRIPT, action, JSON.stringify(payload || {})], {
        cwd: PROJECT_ROOT,
        encoding: 'utf-8',
        timeout: 20000,
    });
    if (out.error) {
        return { ok: false, error: out.error.message || String(out.error) };
    }
    if (out.status !== 0) {
        return { ok: false, error: (out.stderr || '').trim() || `python exited with ${out.status}` };
    }
    const lines = String(out.stdout || '').split('\n').map((s) => s.trim()).filter(Boolean);
    const tail = lines.length ? lines[lines.length - 1] : '{}';
    try {
        return JSON.parse(tail);
    } catch (_e) {
        return { ok: false, error: 'runtime bridge output parse failed' };
    }
}
ipcMain.handle('galaxy:get-runtime-status', async () => _runRuntimeBridge('status'));
ipcMain.handle('galaxy:test-runtime', async (_event, runtime) => {
    if (!['docker', 'podman'].includes(String(runtime || ''))) {
        return { ok: false, error: 'invalid runtime' };
    }
    return _runRuntimeBridge('test', { runtime });
});
ipcMain.handle('galaxy:save-runtime', async (_event, runtime) => {
    if (!['docker', 'podman'].includes(String(runtime || ''))) {
        return { ok: false, error: 'invalid runtime' };
    }
    return _runRuntimeBridge('save', { runtime });
});

ipcMain.on('set-ignore-mouse', (event, ignore) => {
    if (typeof ignore !== 'boolean') return;
    if (mainWindow) {
        mainWindow.setIgnoreMouseEvents(ignore, { forward: true });
    }
});

// 灵动岛上点「打开面板」：只开不关。已经开着就拉到前面 —— 走 togglePanel 的话正开着的面板会被它关掉。
ipcMain.on('galaxy:open-panel', () => {
    if (panelWindow && !panelWindow.isDestroyed() && panelWindow.isVisible()) {
        panelWindow.focus();
        return;
    }
    togglePanel();
});

// ═══════════════════════════════════════════
// Desktop Perception — 摄像头/麦克风/屏幕连续感知
// ═══════════════════════════════════════════

// 渲染层询问是否启用 + 采集参数
ipcMain.handle('galaxy:perception-config', () => ({
    enabled: perceptionEnabled,
    intervalMs: PERCEPTION_INTERVAL_MS,
    video: true,
    audio: true,
}));

// 渲染层采到的帧/音频 → 转发到网关的桌面感知接收端
let _perceptionFailCount = 0;
let _perceptionFailLogAt = 0;
let _perceptionConsecutiveFails = 0;
let _perceptionCircuitTrips = 0;
let _perceptionCircuitOpenUntil = 0;
// 同时在送的上限。感知帧是**周期快照**,只有最新的有用:后端忙的时候上一份还没送完,这一份直接丢 ——
// 不丢的话,几秒的卡顿会积出几十份,卡顿一过全部同时压向后端(Windows 真机日志里「几十个请求同一毫秒完成、
// 各自耗时 5.4 秒」),连面板的轻量接口也被拖慢。音频是连续的录音片段,留得宽一点。
const _PERCEPTION_MAX_IN_FLIGHT = { frame: 2, audio: 3 };
const _perceptionInFlight = { frame: 0, audio: 0 };
ipcMain.on('galaxy:desktop-perception', async (_event, payload) => {
    if (!perceptionEnabled || !payload) return;
    if (typeof payload !== 'object') return;
    const now = Date.now();
    if (_perceptionCircuitOpenUntil > now) return;
    const kind = payload.type === 'frame' || payload.type === 'audio' ? payload.type : null;
    if (kind && _perceptionInFlight[kind] >= _PERCEPTION_MAX_IN_FLIGHT[kind]) return;
    if (kind) _perceptionInFlight[kind]++;
    try {
        if (payload.type === 'frame' && payload.image_base64) {
            if (!_isValidPerceptionBase64(payload.image_base64)) return;
            const url = `${GATEWAY_BASE}/api/perception/desktop/frame`;
            await fetch(url, withLocalAuth(url, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    image_base64: payload.image_base64,
                    mime: payload.mime || 'image/jpeg',
                    source: payload.source || 'desktop_camera',
                }),
            }));
        } else if (payload.type === 'audio' && payload.audio_base64) {
            if (!_isValidPerceptionBase64(payload.audio_base64)) return;
            const url = `${GATEWAY_BASE}/api/perception/desktop/audio`;
            await fetch(url, withLocalAuth(url, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    audio_base64: payload.audio_base64,
                    mime: payload.mime || 'audio/webm',
                }),
            }));
        } else {
            return;
        }
        if (_perceptionConsecutiveFails > 0 || _perceptionCircuitOpenUntil > 0) {
            console.log('[Perception] forward 已恢复，自动退出退避模式');
        }
        _perceptionConsecutiveFails = 0;
        _perceptionCircuitTrips = 0;
        _perceptionCircuitOpenUntil = 0;
    } catch (e) {
        // 后端未就绪/网络抖动等非致命；丢弃本帧即可。
        // 限流日志：每帧都打会把 electron.log 刷爆（摄像头每 2s 一帧）。只在【首次】和【每 30s】
        // 各打一次，并带累计次数，既能看见问题又不淹没真正的报错。
        _perceptionFailCount++;
        _perceptionConsecutiveFails++;
        if (_perceptionConsecutiveFails >= PERCEPTION_CB_FAIL_THRESHOLD) {
            const backoff = Math.min(PERCEPTION_CB_MAX_DELAY_MS, PERCEPTION_CB_BASE_DELAY_MS * Math.pow(2, _perceptionCircuitTrips));
            _perceptionCircuitTrips++;
            _perceptionCircuitOpenUntil = Date.now() + backoff;
            _perceptionConsecutiveFails = 0;
            console.warn(`[Perception] 连续失败触发退避，暂停发送 ${Math.round(backoff / 1000)}s`);
        }
        const _now = Date.now();
        if (_now - _perceptionFailLogAt > 30000) {
            console.warn(`[Perception] forward 失败（已累计 ${_perceptionFailCount} 帧）：` +
                `${e && e.message} — 目标 ${GATEWAY_BASE}/api/perception/desktop/*；` +
                `请确认后端网关在 ${GATEWAY_BASE} 正常监听。`);
            _perceptionFailLogAt = _now;
        }
    } finally {
        if (kind) _perceptionInFlight[kind]--;
    }
});

// ═══════════════════════════════════════════
// Configuration Management — Python Backend
// ═══════════════════════════════════════════

// 内存中的配置缓存
let configCache = {};      // 精简版(模型 tab):{api_base_url, ws_url, status, configured, values}
let settingsCache = {};    // 完整明细(设置 tab):{KEY: {value, default, type, category, description}}

// ── 后端就绪前的启动竞态 ──
// 真机复现过:Python 后端首次启动(尤其要下语音模型)可能要 1~2 分钟才真正监听
// 端口,但 Electron 面板几乎立刻就能打开、可交互。用户这段时间内点「保存」，
// fetch() 直接 ECONNREFUSED，之前【不重试】就直接判失败——用户看到的是一句
// 干巴巴的"fetch failed"，会以为"所有 API 保存都不管用"，其实只是后端还没
// 起来。这里给 GET/POST 都加一层重试(短间隔、有限次数)，把这类纯粹的启动期
// 时序问题吸收掉，不再让用户在这个窗口内的操作直接判死。
// 真机复现过首次启动光下载语音模型就要 1~2 分钟，重试预算按此设(约 60s 封顶)——
// 短了盖不住真实的首次启动窗口，长了会让用户的一次点击卡住看起来像"没反应"。
//
// 真 bug 修复(面板"保存 API key 直接失败"排查):这个 60s 预算此前是【单次
// 尝试无上限】的计数重试(retries × delayMs)——一次卡死不断的连接可能吃光整个
// 预算,且渲染层(ModelsTab.tsx)自己另外套了一个独立的 20s withTimeout 死线，
// 两个数字从未对齐过：渲染层 20s 一到就先报"保存失败"，主进程这边却可能在
// 30~60s 后才真的存成功——用户看到一次本可避免的假失败。
// 现在改成【墙钟时间片】循环:总预算(budgetMs)不变，但新增单次尝试的硬上限
// (attemptTimeoutMs，AbortController 强制中断)，避免一次卡死的连接吃光整个
// 预算；渲染层则改为通过 galaxy:get-config-save-timeout-ms 现查这里的真实
// 预算，不再自己维护一份独立数字（见下方 handler）。
const CONFIG_FETCH_BUDGET_MS = 60000;        // 总预算，不变——仍对应文档化的
                                              // 冷启动窗口(约 60s 封顶)
const CONFIG_FETCH_ATTEMPT_TIMEOUT_MS = 8000; // 新增:单次尝试的硬上限
const CONFIG_FETCH_RETRY_DELAY_MS = 2500;    // 不变
async function fetchWithRetry(url, options, {
    budgetMs = CONFIG_FETCH_BUDGET_MS,
    delayMs = CONFIG_FETCH_RETRY_DELAY_MS,
    attemptTimeoutMs = CONFIG_FETCH_ATTEMPT_TIMEOUT_MS,
} = {}) {
    const deadline = Date.now() + budgetMs;
    let lastErr;
    for (;;) {
        const ctrl = new AbortController();
        const timer = setTimeout(() => ctrl.abort(), attemptTimeoutMs);
        try {
            return await fetch(url, { ...withLocalAuth(url, options), signal: ctrl.signal });
        } catch (e) {
            lastErr = e;
        } finally {
            clearTimeout(timer);
        }
        if (Date.now() >= deadline) break;
        await new Promise((r) => setTimeout(r, delayMs));
        if (Date.now() >= deadline) break;
    }
    throw lastErr;
}

// ── 后台刷新(不阻塞 IPC 调用本身)──
// 之前 galaxy:get-config / galaxy:get-settings 的 ipcMain.handle 直接
// await fetchWithRetry(...)——renderer 端 window.galaxyAPI.getConfig() 这个
// Promise 要挂到内部重试预算跑完(最长 ~60s)才会 resolve,「模型」/「设置」
// tab 打开后就跟着卡住转圈那么久,填不进 API Key。真机反馈"每次打开都要
// 等它半天"根因就在这里,不是渲染层的 loading 判断问题。
// 现在:IPC 调用立即返回当前已知缓存(哪怕是空对象/上一次的旧值),真正的
// 网络请求(含重试预算)转入后台异步进行；拿到新数据后通过
// galaxy:config-ready 广播给所有窗口,渲染层(useConfigCache 的 invalidate())
// 收到后就地重新取一次(此时缓存已是最新值,近乎瞬时),不需要用户手动切走
// 再切回来。用 in-flight 标记去重,避免同一时间起多条重试链。
let configRefreshInFlight = false;
let settingsRefreshInFlight = false;

function broadcastConfigReady(kind) {
    BrowserWindow.getAllWindows().forEach((w) => {
        if (!w.isDestroyed()) w.webContents.send('galaxy:config-ready', kind);
    });
}

function scheduleConfigRefresh() {
    if (configRefreshInFlight) return;
    configRefreshInFlight = true;
    (async () => {
        try {
            const response = await fetchWithRetry(`${GATEWAY_BASE}/api/config`);
            if (response.ok) {
                configCache = await response.json();
                broadcastConfigReady('config');
            }
        } catch (e) {
            console.error('[Main] 配置后台刷新仍失败(后端可能还没起来):', e.message);
        } finally {
            configRefreshInFlight = false;
        }
    })();
}

function scheduleSettingsRefresh() {
    if (settingsRefreshInFlight) return;
    settingsRefreshInFlight = true;
    (async () => {
        try {
            const response = await fetchWithRetry(`${GATEWAY_BASE}/api/config/all`);
            if (response.ok) {
                settingsCache = await response.json();
                broadcastConfigReady('settings');
            }
        } catch (e) {
            console.error('[Main] 设置明细后台刷新仍失败(后端可能还没起来):', e.message);
        } finally {
            settingsRefreshInFlight = false;
        }
    })();
}

// GET 配置(精简版 —— 模型 tab):立即返回当前缓存,后台异步刷新。
ipcMain.handle('galaxy:get-config', () => {
    scheduleConfigRefresh();
    return configCache;
});

// GET 配置(完整明细 —— 设置 tab):立即返回当前缓存,后台异步刷新。
ipcMain.handle('galaxy:get-settings', () => {
    scheduleSettingsRefresh();
    return settingsCache;
});

// SET 配置（批量更新）
// 真机复现过:用户在后端刚起步(下载语音模型等)那 1~2 分钟内点保存 API Key，
// fetch 直接连接被拒——不重试的话，用户这次操作会被判定为彻底失败，会
// 误以为"这个 Key 存不进去/这套东西坏了"，实际上只是碰上了启动期的窗口，
// 稍后重试本该就能成功。这里跟 GET 一样加重试，把这类瞬时不可达吸收掉。
ipcMain.handle('galaxy:set-config', async (_, config) => {
    if (!config || typeof config !== 'object' || Array.isArray(config)) {
        return { success: false, error: '配置格式无效 / Invalid config payload: expected object' };
    }
    for (const [k, v] of Object.entries(config)) {
        if (typeof k !== 'string' || !k.trim()) {
            return { success: false, error: '配置键无效' };
        }
        if (!['string', 'number', 'boolean'].includes(typeof v)) {
            return { success: false, error: `配置值类型无效: ${k}` };
        }
    }
    try {
        const response = await fetchWithRetry(`${GATEWAY_BASE}/api/config`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            // 后端 ConfigUpdateRequest 要求 {config: {...}} 形状，不能直接发裸对象
            body: JSON.stringify({ config }),
        });
        if (response.ok) {
            configCache = { ...configCache, ...config };
            // 同步更新完整明细缓存里对应项的 value(保持 ConfigItem 形状,
            // 不用裸字符串覆盖整项 —— 否则设置 tab 下次渲染会读到 undefined)。
            Object.entries(config).forEach(([k, v]) => {
                if (settingsCache[k]) settingsCache[k] = { ...settingsCache[k], value: v };
            });
            // 广播到所有窗口(裸的 {KEY: 新值} —— 由各 tab 自行按需合并到自己的形状)。
            BrowserWindow.getAllWindows().forEach(w => {
                w.webContents.send('galaxy:config-update', config);
            });
            return { success: true };
        }
        // 修复:之前不管后端返回 400 还是 500，一律折叠成同一句
        // 'Backend rejected config'，后端 HTTPException 里真正有用的 detail
        // (比如"Unknown config key: XXX"、".env 写入失败: ...")被直接丢弃，
        // 前端只能显示"保存失败"四个字，没法自己排查。这里改成尽量读出
        // 后端返回体里的 detail/error/message 字段透传给渲染层。
        let detail = `HTTP ${response.status}`;
        try {
            const body = await response.json();
            detail = body.detail || body.error || body.message || detail;
        } catch (parseErr) {
            // 响应体不是 JSON（罕见），退回状态码文案
        }
        return { success: false, error: detail };
    } catch (e) {
        console.error('[Main] Failed to set config (已重试仍失败):', e.message);
        return { success: false, error: `无法连接后端(已重试多次)：${e.message} —— 后端可能仍在启动中，请稍后重试` };
    }
});

// 渲染层需要知道这条 IPC 实际能跑多久，才能把自己的 withTimeout 设得比这个
// 真实预算更长——否则会出现渲染层已经判"超时失败"、主进程这边还在后台
// 重试并最终成功的错位(用户看到假失败)。这里把 CONFIG_FETCH_BUDGET_MS +
// 单次尝试上限 + 一点 IPC/序列化余量一并吐给渲染层，渲染层不再自己维护一份
// 独立数字(否则两边永远有再次漂移的可能)。
const CONFIG_SAVE_CLIENT_MARGIN_MS = 10000;
ipcMain.handle('galaxy:get-config-save-timeout-ms', () =>
    CONFIG_FETCH_BUDGET_MS + CONFIG_FETCH_ATTEMPT_TIMEOUT_MS + CONFIG_SAVE_CLIENT_MARGIN_MS
); // = 78000ms 今日实际值；main.js 改动后渲染层兜底常量需同步更新

// 保存配置到文件
ipcMain.handle('galaxy:save-config', async () => {
    try {
        const response = await fetchWithRetry(`${GATEWAY_BASE}/api/config/save`, {
            method: 'POST',
        });
        return { success: response.ok };
    } catch (e) {
        return { success: false, error: `无法连接后端(已重试多次)：${e.message}` };
    }
});
