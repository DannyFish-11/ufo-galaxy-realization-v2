'use strict';
/**
 * 面板的行为：真的打开打包后的 dist/，后端用拦截的方式给，问浏览器屏幕上到底发生了什么。
 *
 * 钉的都是读源码证明不了的：
 *   · 它忙的时候发送键真的变成停止键，按下去先让后端停；
 *   · 叫停那一刻正在飞的操作说「不确定」，不说「失败」；
 *   · 自己发起的那一轮不会在对话里出现两遍（后端也会把它推到 WS 上）；别的界面（语音）说的会出现；
 *   · 面板关着时说过的话，重开就在 —— 打开时读的是后端的对话主线；
 *   · 此刻在哪一相只认 WS —— SSE 的 phase 帧不能把线和岛带偏；
 *   · 后台自发的委托没做完，打开时提示一次、并说「不会自动重试」；额度用完这类正常治理不打扰人。
 */
const { test, before, after } = require('node:test');
const assert = require('node:assert/strict');
const { launch, until, openPanel, gate } = require('./harness');

let browser;
let skipped = false;

before(async (t) => {
  browser = await launch(t);
  skipped = browser === null;
});
after(async () => {
  if (browser) await browser.close();
});

const say = (page, text) =>
  page.fill('.field input', text).then(() => page.press('.field input', 'Enter'));
const turns = (page, role) =>
  page.$$eval(`.turn[data-role="${role}"]`, (ns) => ns.map((n) => n.textContent));
const sendMode = (page) => page.$eval('.send', (b) => b.dataset.mode);
const waitWs = async (ws) => {
  const deadline = Date.now() + 8000;
  while (!ws.opened && Date.now() < deadline) await new Promise((r) => setTimeout(r, 25));
  assert.ok(ws.opened, '面板没连上 /ws/desktop-presence');
};

test('忙的时候发送键是停止键；按下去先让后端停；正在飞的操作说「不确定」', async (t) => {
  if (skipped) return;
  const running = gate();
  const stopCalls = [];
  const { ctx, page } = await openPanel(browser, {
    'GET /api/v1/sessions/primary': () => ({ json: { success: true, session_id: '' } }),
    'POST /api/v1/chat/stream': async () => {
      await running.wait; // 这一轮一直在跑，直到有人按停
      return {
        sse: [
          { type: 'meta', session_id: 's-1' },
          { type: 'done', response: '', stopped: true, unknown_actions: [{ summary: 'click(x=320, y=180)' }] },
        ],
      };
    },
    'POST /api/v1/presence/stop': ({ url }) => {
      stopCalls.push(url.searchParams.get('reason'));
      running.open();
      return { json: { success: true, stopped: [{ source: 'chat' }], reason: 'panel' } };
    },
  });
  try {
    assert.equal(await sendMode(page), 'send');
    await say(page, '帮我把桌面整理一下');
    await until(page, () => document.querySelector('.send').dataset.mode === 'stop');
    await page.click('.send');
    await until(page, () => document.querySelector('.send').dataset.mode === 'send');

    assert.deepEqual(stopCalls, ['panel'], '按停止没有先去让后端停（只断开 SSE 停不住它在动鼠标键盘）');
    const reply = (await turns(page, 'agent')).join('\n');
    assert.match(reply, /你叫停的/, '被叫停的那一轮不能说成「后端什么都没给」');
    assert.match(reply, /不确定/, '叫停那一刻正在飞的操作可能已经执行了 —— 要说不确定');
    assert.match(reply, /click\(x=320, y=180\)/, '没说是哪一步');
    assert.match(reply, /先看一眼屏幕/, '只说不确定、不说该做什么，等于把问题丢给人');
  } finally {
    await ctx.close();
  }
});

test('自己发起的那一轮不出现两遍；别的界面（语音）说的会出现', async (t) => {
  if (skipped) return;
  const running = gate();
  let clientId = null;
  const { ctx, page, ws } = await openPanel(browser, {
    'GET /api/v1/sessions/primary': () => ({ json: { success: true, session_id: '' } }),
    'POST /api/v1/chat/stream': async ({ body }) => {
      clientId = body.client_id;
      await running.wait;
      return { sse: [{ type: 'meta', session_id: 's-1' }, { type: 'done', response: 'ok' }] };
    },
  });
  try {
    await waitWs(ws);
    await say(page, '今天几号');
    await until(page, () => document.querySelectorAll('.turn[data-role="user"]').length === 1);
    while (!clientId) await new Promise((r) => setTimeout(r, 25));
    assert.ok(clientId.length >= 8, '发起这一轮没带 client_id，回声就认不出来');

    const push = (payload) => ws.server.send(JSON.stringify({ type: 'conversation', payload }));
    // 后端把这一轮同步推到 WS 上：自己的回声（带自己的 id）…
    push({ role: 'user', text: '今天几号', final: true, client_id: clientId });
    // …和另一个界面（语音，没有 client_id；或别的面板）说的话。
    push({ role: 'ai', text: '来自语音的一句话', final: true, client_id: '' });
    push({ role: 'ai', text: '来自另一个面板', final: true, client_id: 'other-panel' });
    await until(page, () => document.body.textContent.includes('来自另一个面板'));

    assert.equal((await turns(page, 'user')).filter((x) => x === '今天几号').length, 1, '自己的回声又画了一遍');
    const agent = (await turns(page, 'agent')).join('\n');
    assert.match(agent, /来自语音的一句话/);
    assert.match(agent, /来自另一个面板/);
    running.open();
  } finally {
    running.open();
    await ctx.close();
  }
});

// 2×1 的 PNG：左红右蓝
const PNG = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAIAAAABCAIAAAB7QOjdAAAAD0lEQVR4nGP4z8DAwPAfAAcAAf9+CLHQAAAAAElFTkSuQmCC', 'base64');

/** 扮成粘贴 / 拖放：页面里造一个带文件的事件。 */
const give = (page, how, files) =>
  page.evaluate(({ how, files }) => {
    const dt = new DataTransfer();
    for (const f of files) {
      if (f.text) dt.setData('text/plain', f.text);
      else dt.items.add(new File([Uint8Array.from(atob(f.b64), (c) => c.charCodeAt(0))], f.name, { type: f.type }));
    }
    const init = { bubbles: true, cancelable: true };
    const target = how === 'paste' ? document.querySelector('.field input') : document.body;
    const ev = how === 'paste'
      ? new ClipboardEvent('paste', { ...init, clipboardData: dt })
      : new DragEvent('drop', { ...init, dataTransfer: dt });
    target.dispatchEvent(ev);
    return ev.defaultPrevented;
  }, { how, files });
const image = (name) => ({ name, type: 'image/png', b64: PNG.toString('base64') });
const tray = (page) => page.$$eval('.pics .pic', (n) => n.length);

test('挑图、粘贴、拖进来的图都跟着这句话一起发；发之前拿得掉；发完在对话里看得见', async (t) => {
  if (skipped) return;
  const sent = [];
  const { ctx, page, calls } = await openPanel(browser, {
    'GET /api/v1/sessions/primary': () => ({ json: { success: true, session_id: '' } }),
    'POST /api/v1/chat/stream': ({ body }) => {
      sent.push(body);
      return { sse: [{ type: 'meta', session_id: 's-1' }, { type: 'delta', text: '看到了' }, { type: 'done', response: '看到了' }] };
    },
  });
  try {
    await page.click('.round[data-kind="plus"]');
    const [chooser] = await Promise.all([page.waitForEvent('filechooser'), page.click('.pop-tile >> nth=0')]);
    await chooser.setFiles({ name: '挑的.png', mimeType: 'image/png', buffer: PNG });
    await until(page, () => document.querySelectorAll('.pics .pic').length === 1);
    assert.equal(await page.$eval('.pop[data-side="left"]', (n) => n.dataset.open), 'false', '挑完浮层该收起来');
    assert.ok(await give(page, 'paste', [image('贴的.png')]));
    await until(page, () => document.querySelectorAll('.pics .pic').length === 2);
    assert.ok(await give(page, 'drop', [image('拖的.png')]), '不拦住的话浏览器会离开面板去打开那个文件');
    await until(page, () => document.querySelectorAll('.pics .pic').length === 3);
    await page.click('.pics .pic >> nth=1');
    assert.equal(await tray(page), 2);

    await say(page, '这两张哪里不一样');
    await until(page, () => document.body.textContent.includes('看到了'));
    const images = sent[0].multimodal_context.images;
    assert.deepEqual(images.map((i) => [i.mime, i.source]), [['image/jpeg', 'upload'], ['image/jpeg', 'upload']]);
    assert.equal(Buffer.from(images[0].data, 'base64').subarray(0, 2).toString('hex'), 'ffd8', '发出去的不是真的 JPEG');
    assert.equal(await tray(page), 0, '发完还挂着，下一句会再发一遍');
    assert.equal(await page.$$eval('.thread .attach-img', (ns) => ns.filter((n) => n.naturalWidth === 2).length), 2);
    assert.ok(!calls.some((c) => c.includes('ingest_turns')), '图又被当成文字喂进对话了');

    await say(page, '没图的一句');
    await until(page, () => document.querySelectorAll('.turn[data-role="user"]').length === 2);
    assert.equal(sent[1].multimodal_context, undefined);
  } finally {
    await ctx.close();
  }
});

test('只发图也行；一次最多四张；打不开的说出来；从表格里拷的字照常粘贴', async (t) => {
  if (skipped) return;
  const sent = [];
  const { ctx, page } = await openPanel(browser, {
    'GET /api/v1/sessions/primary': () => ({ json: { success: true, session_id: '' } }),
    'POST /api/v1/chat/stream': ({ body }) => {
      sent.push(body);
      return { sse: [{ type: 'done', response: '好' }] };
    },
  });
  try {
    assert.equal(await give(page, 'paste', [{ text: '单元格' }, image('画面.png')]), false, '带字的粘贴被图抢走了');
    assert.equal(await tray(page), 0);
    const broken = { name: '坏的.png', type: 'image/png', b64: Buffer.from('not an image').toString('base64') };
    await give(page, 'drop', [broken, ...[1, 2, 3, 4, 5].map((i) => image(`${i}.png`))]);
    await until(page, () => document.querySelectorAll('.pics .pic').length === 4);
    const told = (await turns(page, 'agent')).join('\n');
    assert.match(told, /坏的\.png/);
    assert.match(told, /最多带 4 张/);
    await page.press('.field input', 'Enter');
    await until(page, () => document.body.textContent.includes('[图片]'));
    assert.equal(sent[0].multimodal_context.images.length, 4);
  } finally {
    await ctx.close();
  }
});

test('喂进来的文件：中文编码认得，不是文字的（PDF、压缩包）说读不出，不把乱码记成你说的话', async (t) => {
  if (skipped) return;
  let fed = null;
  const { ctx, page } = await openPanel(browser, {
    'GET /api/v1/sessions/primary': () => ({ json: { success: true, session_id: 's-1' } }),
    'GET /api/v1/sessions/s-1/history': () => ({
      json: { success: true, history: [{ role: 'user', content: '看这个', timestamp: 1, metadata: { pictures: 2 } }] },
    }),
    'POST /api/v1/sessions/ingest_turns': ({ body }) => {
      fed = body.turns.map((x) => x.content);
      return { json: { success: true, ingested: fed.length } };
    },
  });
  try {
    await until(page, () => document.body.textContent.includes('2 张图')); // 图不写盘：重开只说当时有几张
    const b64 = (bytes) => Buffer.from(bytes).toString('base64');
    await give(page, 'drop', [
      { name: '国标.txt', type: 'text/plain', b64: b64([0xc4, 0xe3, 0xba, 0xc3]) }, // GBK 的「你好」
      { name: '包.zip', type: 'application/zip', b64: b64([0x50, 0x4b, 3, 4, 0, 0, 0xff, 0xfe, 0]) },
    ]);
    await until(page, () => document.body.textContent.includes('喂进去 1 个文件'));
    assert.deepEqual(fed, ['你好']);
  } finally {
    await ctx.close();
  }
});

test('面板关着时说过的话，重开就在：打开时读的是后端的对话主线', async (t) => {
  if (skipped) return;
  const historyCalls = [];
  const { ctx, page } = await openPanel(browser, {
    'GET /api/v1/sessions/primary': () => ({ json: { success: true, session_id: 'main-1' } }),
    'GET /api/v1/sessions/main-1/history': ({ url }) => {
      historyCalls.push(url.pathname);
      return {
        json: {
          success: true,
          history: [
            { role: 'user', content: '用嘴说的这句', timestamp: '2026-09-26T01:00:00' },
            { role: 'assistant', content: '它自己开口说的这句', timestamp: '2026-09-26T01:00:05' },
          ],
        },
      };
    },
  });
  try {
    await until(page, () => document.body.textContent.includes('它自己开口说的这句'));
    assert.deepEqual(historyCalls, ['/api/v1/sessions/main-1/history']);
    assert.ok((await turns(page, 'user')).includes('用嘴说的这句'));
  } finally {
    await ctx.close();
  }
});

test('此刻在哪一相只认 WS：SSE 的 phase 帧带不偏线和岛', async (t) => {
  if (skipped) return;
  const { ctx, page, ws } = await openPanel(browser, {
    'GET /api/v1/sessions/primary': () => ({ json: { success: true, session_id: '' } }),
    'POST /api/v1/chat/stream': () => ({
      sse: [
        { type: 'meta', session_id: 's-1' },
        { type: 'phase', phase: 'manifest' }, // 面板自己发起的那几轮里，SSE 也会报相位 —— 不能听它的
        { type: 'delta', text: '好' },
        { type: 'done', response: '好' },
        { type: 'phase', phase: 'silent' },
      ],
    }),
  });
  try {
    await waitWs(ws);
    ws.server.send(JSON.stringify({ type: 'state_event', payload: { render: { lifecycle: 'liminal' } } }));
    await until(page, () => document.querySelector('.shell').dataset.phase === 'liminal');

    await say(page, '随便说一句');
    await until(page, () => document.body.textContent.includes('好'));
    await page.waitForTimeout(300);
    assert.equal(
      await page.$eval('.shell', (n) => n.dataset.phase),
      'liminal',
      'SSE 的 phase 帧把相位带偏了 —— 此刻在哪一相只有一个写者（WS 的 render）',
    );
  } finally {
    await ctx.close();
  }
});

test('打开时：上次中断留下的「结果不明」提示一次；没有就一声不吭', async (t) => {
  if (skipped) return;
  const withActions = await openPanel(browser, {
    'GET /api/v1/sessions/primary': () => ({ json: { success: true, session_id: '' } }),
    'GET /api/v1/presence/unresolved-actions': () => ({
      json: { success: true, actions: [{ summary: 'click(x=1, y=2)' }], journal_degraded: false },
    }),
  });
  try {
    await until(withActions.page, () => document.body.textContent.includes('结果不确定'));
    const notice = (await turns(withActions.page, 'agent')).join('\n');
    assert.match(notice, /click\(x=1, y=2\)/);
    assert.match(notice, /先看一眼屏幕/);
  } finally {
    await withActions.ctx.close();
  }

  const none = await openPanel(browser, {
    'GET /api/v1/sessions/primary': () => ({ json: { success: true, session_id: '' } }),
    'GET /api/v1/presence/unresolved-actions': () => ({ json: { success: true, actions: [] } }),
  });
  try {
    await until(none.page, () => true);
    await none.page.waitForTimeout(500);
    assert.equal((await turns(none.page, 'agent')).length, 0, '没有结果不明的操作，就不该冒出任何提示');
  } finally {
    await none.ctx.close();
  }
});

test('打开时：后台自发的委托没做完，提示一次并说「不会自动重试」；额度用完这类不打扰；提示过不重复', async (t) => {
  if (skipped) return;
  const incidents = [
    { kind: 'budget_exhausted', action: 'speak', explanation: '本小时自发开口已用完（12/12）', task: '', t_last: 1700000300 },
    {
      kind: 'delegate_timeout',
      action: 'delegate',
      explanation: '后台任务 15 分钟没有回应，已叫停；已经发出的操作是否落地不确定；不会自动重试',
      task: '整理下载文件夹',
      t_last: 1700000200,
    },
  ];
  const asked = [];
  const { ctx, page } = await openPanel(browser, {
    'GET /api/v1/sessions/primary': () => ({ json: { success: true, session_id: '' } }),
    // 像真的后端一样按 since 过滤
    'GET /api/v1/presence/ambient-status': ({ url }) => {
      const since = Number(url.searchParams.get('since'));
      asked.push(url.searchParams.get('since'));
      return { json: { success: true, enabled: true, incidents: incidents.filter((i) => i.t_last > since) } };
    },
  });
  try {
    await until(page, () => document.body.textContent.includes('后台自发的任务没做完'));
    const notice = (await turns(page, 'agent')).join('\n');
    assert.match(notice, /整理下载文件夹/);
    assert.match(notice, /不会自动重试/);
    assert.doesNotMatch(notice, /已用完/, '额度用完是正常的治理，不是故障，不该为它打扰人');
    assert.equal(asked[0], '0', '第一次打开：还没有提示过的时刻');

    // 同一个浏览器上下文里重开：问的是「提示过的那个时刻之后」，同一件事不再提示第二遍
    await page.reload();
    await page.waitForSelector('.shell');
    await page.waitForTimeout(600);
    assert.equal(asked[1], '1700000200', '提示过的时刻要记住');
    assert.equal((await turns(page, 'agent')).length, 0, '同一件没做完的事不该每次打开都提示');
  } finally {
    await ctx.close();
  }
});

test('新设备来配对：面板上只有「接入」和「不接入」，点了接入后端收到「只这一次」；平常的操作还是四个按钮', async (t) => {
  if (skipped) return;
  const row = (id, what, choices, verb = '') => ({
    request_id: id,
    ack_token: `tok-${id}`,
    action: what,
    risk_level: 'high',
    requested_at: '2026-01-01T00:00:00Z',
    context: { what, target: 'phone-1', waited: true, wait_s: 300, grant_choices: choices, verb },
  });
  let rows = [
    row('pair-1', '让「小米17」接入。它屏幕上显示的是 4827 才点', ['once'], '接入'),
    row('act-1', '打开 客厅灯', ['session', 'once', 'always']),
  ];
  const sent = [];
  const { ctx, page } = await openPanel(browser, {
    'GET /api/v1/sessions/primary': () => ({ json: { success: true, session_id: '' } }),
    'GET /api/v1/approvals': () => ({ json: { ok: true, approvals: rows } }),
    'POST /api/v1/approvals/pair-1': ({ body }) => {
      sent.push(body);
      rows = rows.slice(1);
      return { json: { ok: true } };
    },
  });
  try {
    await until(page, () => document.querySelectorAll('.approvals .up-list > *').length === 2);
    const buttons = () =>
      page.$$eval('.approvals .up-list > *', (cards) =>
        cards.map((c) => [...c.querySelectorAll('button')].map((b) => b.textContent)),
      );
    assert.deepEqual(await buttons(), [
      ['接入', '不接入'],
      ['批准', '只这一次', '一直允许', '不要'],
    ]);
    await page.click('.approvals .up-list > :first-child button');
    await until(page, () => document.querySelectorAll('.approvals .up-list > *').length === 1);
    assert.equal(sent[0].action, 'approve');
    assert.equal(sent[0].grant, 'once');
  } finally {
    await ctx.close();
  }
});

test('附近的设备：扫到的都列出来，点「接入」；要填的当场填，正在填的时候刷新不会把字抹掉', async (t) => {
  if (skipped) return;
  const cand = (id, name, extra = {}) => ({
    candidate_id: id,
    source: 'mdns',
    key: id,
    name,
    addresses: ['192.168.1.9'],
    properties: { label: '安卓电视' },
    identity: {},
    status: 'new',
    present: true,
    join_path: 'ha_flow',
    how: '由 Home Assistant 接',
    needs: {},
    error: '',
    ...extra,
  });
  let rows = [
    cand('tv', '客厅电视'),
    cand('lock', '门锁', { properties: { label: 'HomeKit 配件' } }),
    cand('reg', '陌生平板', { join_path: 'self_registered', properties: { registration: { device_type: 'android' } } }),
    cand('old', '早就接好的', { status: 'joined' }),
    cand('gone', '已经走了的', { present: false }),
  ];
  const posted = [];
  let scans = 0;
  const { ctx, page } = await openPanel(browser, {
    'GET /api/v1/sessions/primary': () => ({ json: { success: true, session_id: '' } }),
    'GET /api/v1/onboarding/overview': () => ({ json: { success: true, enabled: true, candidates: rows } }),
    'POST /api/v1/onboarding/scan': () => {
      scans += 1;
      return { json: { success: true } };
    },
    'POST /api/v1/onboarding/candidates/tv/join': ({ body }) => {
      posted.push(body);
      rows = rows.filter((r) => r.candidate_id !== 'tv');
      return { json: { success: true, outcome: { kind: 'joined', needs: {} } } };
    },
    'POST /api/v1/onboarding/candidates/lock/join': ({ body }) => {
      posted.push(body);
      const needs = { what: '填门锁上的配对码', inputs: [{ name: 'pairing_code' }] };
      rows = rows.map((r) => (r.candidate_id === 'lock' ? { ...r, status: 'needs_human', needs } : r));
      return { json: { success: true, outcome: { kind: 'needs_human', needs } } };
    },
    'POST /api/v1/onboarding/candidates/reg/ignore': () => {
      rows = rows.filter((r) => r.candidate_id !== 'reg');
      return { json: { success: true } };
    },
  });
  const names = () => page.$$eval('.nearby .up-top b', (ns) => ns.map((n) => n.textContent));
  const press = (name, text) =>
    page.locator('.nearby .up-card', { hasText: name }).getByRole('button', { name: text, exact: true }).click();
  try {
    await page.getByRole('button', { name: '设置', exact: true }).click();
    await page.getByRole('button', { name: '全部设置' }).click();
    await until(page, () => document.querySelectorAll('.nearby .up-card').length === 3);
    assert.deepEqual(await names(), ['陌生平板', '客厅电视', '门锁'], '自己找上门的排最前；接好的和不在了的不列');
    assert.equal(scans, 1, '打开时让后端扫一遍');

    await press('客厅电视', '接入');
    await until(page, () => document.querySelector('.nearby .up-notice').textContent.includes('接进来了'));
    assert.deepEqual(posted[0], { inputs: {} });

    await press('门锁', '接入');
    await page.waitForSelector('.nearby input[name=pairing_code]');
    await page.fill('.nearby input[name=pairing_code]', '123-45');
    rows = [...rows, cand('new', '新冒出来的灯')];
    await until(page, () => document.querySelectorAll('.nearby .up-card').length === 3);
    assert.equal(await page.inputValue('.nearby input[name=pairing_code]'), '123-45', '刷新不能抹掉正在填的');
    assert.equal(await page.evaluate(() => document.activeElement.name), 'pairing_code', '也不能抢走焦点');
    await page.press('.nearby input[name=pairing_code]', 'Enter');
    await until(page, () => document.querySelector('.nearby .up-notice').textContent.includes('还差一步'));
    assert.deepEqual(posted.at(-1), { inputs: { pairing_code: '123-45' } });

    await press('陌生平板', '不接入');
    await until(page, () => ![...document.querySelectorAll('.nearby .up-top b')].some((n) => n.textContent === '陌生平板'));
  } finally {
    await ctx.close();
  }
});

// ── 设备 ────────────────────────────────────────────────────────────────────

const dev = (id, name, kind, more = {}) => ({
  id, name, kind, state: 'online', path: 'lan', away: false, battery: null, last_seen: Date.now(), doing: [], ...more,
});
const FEED = {
  devices: [
    dev('desktop_local', '这台电脑', 'computer', { path: 'local' }),
    dev('phone', '小米 14', 'phone', { battery: 82, away: true, doing: ['打开相册', '找照片'] }),
    dev('watch', '手表', 'watch', { state: 'seen', path: '', away: true }),
    dev('old', '旧笔记本', 'computer', { state: 'offline', last_seen: null }),
  ],
  works: [
    { id: 'w1', title: '挑十张照片发给家里', devices: ['phone'], steps: 2, of: 4 },
    { id: 'w2', title: '查车票', devices: [], steps: 0, of: 0 },
  ],
};
const feed = (ws, over = {}) => ws.server.send(JSON.stringify({ type: 'panel_feed', feed: { ...FEED, ...over } }));

test('岛：收着看得出有哪些设备、几件事同时在做；展开写清每件事用着哪几台、每台怎么样', async (t) => {
  if (skipped) return;
  const { ctx, page, ws } = await openPanel(browser);
  try {
    await waitWs(ws);
    feed(ws);
    await until(page, () => document.querySelector('.mini-works').textContent === '2 件');
    const depths = await page.$$eval('.island-mini .dev-icon', (ns) => ns.map((n) => n.dataset.depth));
    assert.deepEqual(depths, ['2', '3', '1'], '一种设备一枚：电脑连着、手机在忙、手表只是看得到');

    await page.click('.island');
    await until(page, () => document.querySelector('.island').getAnimations({ subtree: true }).every((a) => a.playState !== 'running' || a.effect.getTiming().iterations === Infinity));
    const rows = await page.$$eval('.dev-list .unit', (ns) => ns.map((n) => [...n.querySelectorAll('span')].map((s) => s.textContent)));
    assert.deepEqual(rows, [
      ['挑十张照片发给家里', '小米 14 · 2 / 4 步'],
      ['查车票', '刚开始'],
      ['这台电脑', '空着'],
      ['小米 14', '在做 2 件 · 打开相册'],
      ['手表', '看得到，没连着'],
      ['旧笔记本', '从没连上过'],
    ]);
    assert.equal(await page.textContent('.dev-key b'), '2 台连着 · 同时 2 件');
    const cut = await page.$eval('.island-full', (n) => n.scrollHeight - n.clientHeight);
    assert.ok(cut <= 1, `内容多了要跟着长高，别藏到底下（藏了 ${cut}px）`);
  } finally {
    await ctx.close();
  }
});

test('岛：感知按停之后，收着也看得见', async (t) => {
  if (skipped) return;
  const { ctx, page, ws } = await openPanel(browser);
  try {
    await waitWs(ws);
    feed(ws);
    await until(page, () => document.querySelectorAll('.island-mini .dev-icon').length === 3);
    ws.server.send(JSON.stringify({ type: 'state_event', payload: {
      render: {
        lifecycle: 'silent', previous_lifecycle: null, transition_kind: 'none', transition_seq: 0,
        last_transition: 'none', continuum_phase: 'formless', is_returning: false, liminal_activity: 'none',
        hybrid_execution: { is_decided: false, mode: 'none', reason: '', confidence: 0 },
        acting: false, stop_key: '', source: 'continuum', degraded: false, degrade_reason: null,
        collapse_tendency: 0.2, retreat_tendency: 0.1, stability: 0.9,
        perception: { source: 'live', is_sensing: false, privacy_paused: true, ambient_action: 'none', ambient_rationale: '', modalities: [] },
      },
    } }));
    await until(page, () => document.querySelectorAll('.island-mini .dev-icon').length === 4);
    assert.match(await page.getAttribute('.island', 'aria-label'), /感知已暂停/);
  } finally {
    await ctx.close();
  }
});

test('我的设备：改名、移除在面板上就办完；私有网络登录、选填管理密钥也在这里', async (t) => {
  if (skipped) return;
  const sent = [];
  let here = { state: 'logged_out', ips: [], control_url: '' };
  let configured = false;
  const { ctx, page, ws } = await openPanel(browser, {
    'GET /api/v1/onboarding/overview': () => ({ json: { success: true, enabled: true, candidates: [] } }),
    'GET /api/v1/tailnet/status': () => ({
      json: { success: true, official: true, configured, login_url: '', error: '', this_computer: here },
    }),
    'POST /api/v1/tailnet/join-this-computer': () => {
      sent.push('join');
      here = { state: 'running', ips: ['100.64.0.7'], control_url: 'https://controlplane.tailscale.com' };
      return { json: { state: 'joined' } };
    },
    'PATCH /api/v1/onboarding/members/phone': ({ body }) => {
      sent.push(['rename', body]);
      return { json: { success: true } };
    },
    'DELETE /api/v1/onboarding/members/phone': () => {
      sent.push('remove');
      return { json: { success: true, tailnet: { tailnet_removed: false, how_to_fix: '名单里还留着' } } };
    },
  });
  const row = page.locator('.mine .up-list .up-card', { hasText: '手机' });
  try {
    await waitWs(ws);
    feed(ws, { devices: [FEED.devices[0], dev('phone', '小米手机', 'phone', { away: true })], works: [] });
    await page.getByRole('button', { name: '设置', exact: true }).click();
    await page.getByRole('button', { name: '全部设置' }).click();
    await row.waitFor();
    assert.equal(await page.locator('.mine .up-card', { hasText: '这台电脑' }).first().getByText('移除').count(), 0, '这台电脑不能移除');

    await row.getByRole('button', { name: '改名' }).click();
    await page.fill('.mine input[name=device_name]', '我的手机');
    feed(ws, { devices: [FEED.devices[0], dev('phone', '小米手机', 'phone', { battery: 50 })], works: [] });
    await until(page, () => document.querySelector('.mine').textContent.includes('50%'));
    assert.equal(await page.inputValue('.mine input[name=device_name]'), '我的手机', '刷新不能抹掉正在改的名字');
    await page.press('.mine input[name=device_name]', 'Enter');
    await until(page, () => !document.querySelector('.mine input[name=device_name]'));
    assert.deepEqual(sent, [['rename', { name: '我的手机' }]]);

    await row.getByRole('button', { name: '移除' }).click();
    assert.equal(sent.length, 1, '点一下只是问');
    await row.getByRole('button', { name: '真的移除' }).click();
    await until(page, () => document.querySelector('.mine .up-notice').textContent.includes('名单里还留着'));
    assert.equal(sent.at(-1), 'remove');

    const net = page.locator('.net-card');
    await net.getByRole('button', { name: '登录' }).click();
    await until(page, () => document.querySelector('.net-card').textContent.includes('100.64.0.7'));
    assert.equal(sent.at(-1), 'join');
    assert.equal(await net.locator('input[name=tailscale_key]').count(), 1);
  } finally {
    await ctx.close();
  }
});

test('按一下空格就开始听，说的字边说边出来，再按一下就不听了；打字时空格还是空格', async (t) => {
  if (skipped) return;
  const asked = [];
  const { ctx, page, ws } = await openPanel(browser, {
    'GET /api/v1/sessions/primary': () => ({ json: { success: true, session_id: '' } }),
    'POST /api/config': ({ body }) => {
      asked.push(body.config);
      return { json: { success: true } };
    },
  });
  const hear = (now) =>
    ws.server.send(JSON.stringify({ type: 'hearing', payload: { on: true, level: 0, words: '', why: '', ...now } }));
  const hint = (want) => until(page, (w) => document.querySelector('.field input').placeholder.includes(w), want);
  try {
    await waitWs(ws);
    assert.ok(await page.$eval('.mic', (b) => b.hidden), '后端还没说在不在听，就不能画成「关着」');
    hear({ on: false, phase: 'off' });
    await hint('按一下空格说话');

    await page.focus('.field input');
    await page.keyboard.press('Space');
    await until(page, () => true);
    assert.deepEqual(asked, [{ GALAXY_VOICE: 'true' }]);
    assert.equal(await page.inputValue('.field input'), '', '按空格说话，不能在框里留一个空格');

    hear({ phase: 'hearing', level: 3, words: '明天早上八点' });
    await hint('明天早上八点');
    assert.equal(await page.getAttribute('.mic', 'aria-pressed'), 'true');
    assert.notEqual(await page.$eval('.mic', (b) => getComputedStyle(b).boxShadow), 'none', '听见声音，键要看得出来');
    hear({ phase: 'dead' });
    await hint('静音键');

    await page.evaluate(() => document.activeElement.blur());
    await page.keyboard.press('Space');
    await page.click('.mic');
    await until(page, () => true);
    assert.deepEqual(asked.slice(1), [{ GALAXY_VOICE: 'false' }, { GALAXY_VOICE: 'false' }]);

    await page.fill('.field input', '你好');
    await page.press('.field input', 'Space');
    assert.equal(await page.inputValue('.field input'), '你好 ', '框里有字时，空格就是空格');
    assert.equal(asked.length, 3);
  } finally {
    await ctx.close();
  }
});
