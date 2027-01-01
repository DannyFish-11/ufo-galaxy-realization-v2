'use strict';
/** 摄像头、屏幕、麦克风中途断了（拔掉、被占走）要自己接回来，不用重开。真浏览器里跑，设备是 Chromium 自带的假设备。 */
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { RENDERER, REQUIRE, until } = require('./harness');
const path = require('node:path');

test('断了的那一路自己接回来，别的路不受影响', async (t) => {
  let browser;
  try {
    browser = await chromium.launch({ args: ['--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] });
  } catch (err) {
    if (REQUIRE) throw err;
    return t.skip('没有可用的 Chromium');
  }
  try {
    const ctx = await browser.newContext();
    await ctx.route('http://localhost/**', (r) => r.fulfill({ contentType: 'text/html', body: '<body></body>' }));
    const page = await ctx.newPage();
    await page.goto('http://localhost/');
    await page.evaluate(() => {
      window.got = { desktop_camera: 0, desktop_screen: 0, audio: 0 };
      window.streams = []; window.refuse = 0;
      const md = navigator.mediaDevices, ask = md.getUserMedia.bind(md);
      for (const name of ['getUserMedia', 'getDisplayMedia']) {
        const real = name === 'getUserMedia';
        md[name] = async (want) => {
          if (window.refuse > 0) { window.refuse--; throw new DOMException('gone', 'NotFoundError'); }
          // 无头浏览器没有屏幕可录，用假摄像头的画面顶上；要证明的是断了会再要一次
          const s = await ask(real ? want : { video: true });
          window.streams.push({ kind: real ? (want.audio ? 'audio' : 'camera') : 'screen', s });
          return s;
        };
      }
      window.unplug = (kind) => {
        const { s } = window.streams.filter((x) => x.kind === kind).pop();
        s.getTracks().forEach((k) => { k.stop(); k.dispatchEvent(new Event('ended')); });
      };
      window.galaxyAPI = {
        getPerceptionConfig: async () => ({ enabled: true, intervalMs: 500, audio: true, video: true }),
        sendDesktopPerception: (p) => { window.got[p.type === 'audio' ? 'audio' : p.source]++; },
      };
    });
    await page.addScriptTag({ path: path.join(RENDERER, 'perception-capture.js') });
    await until(page, () => Object.values(window.got).every((n) => n >= 1));

    for (const [kind, key] of [['camera', 'desktop_camera'], ['screen', 'desktop_screen'], ['audio', 'audio']]) {
      await page.evaluate((k) => { window.refuse = 1; window.unplug(k); }, kind);
      await page.waitForTimeout(900);
      const [before, asked] = await page.evaluate((k) => [window.got[k], window.streams.length], key);
      await page.waitForTimeout(700);
      assert.equal(await page.evaluate((k) => window.got[k], key), before, `${kind} 断了就不该再送`);
      // 第一次去要还没有（refuse）；插回来的那一下再要，就有了
      await until(page, () => window.refuse === 0);
      await page.evaluate(() => navigator.mediaDevices.dispatchEvent(new Event('devicechange')));
      await until(page, ([k, n]) => window.got[k] > n, [key, before]);
      assert.ok(await page.evaluate(() => window.streams.length) === asked + 1, '只重新要断了的那一路');
    }
  } finally {
    await browser.close();
  }
});
