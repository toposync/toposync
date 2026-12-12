const { test, expect } = require('@playwright/test');
const fs = require('node:fs');
const path = require('node:path');
const { execFileSync } = require('node:child_process');

let clip;
test.beforeAll(() => {
  const directory = path.resolve(process.env.TOPOSYNC_TEST_ARTIFACT_DIR || path.join(require('node:os').tmpdir(), 'toposync-stream-player-validation'));
  fs.mkdirSync(directory, { recursive: true });
  const file = path.join(directory, 'clock.mp4');
  execFileSync('ffmpeg', [
    '-hide_banner', '-loglevel', 'error', '-y', '-f', 'lavfi',
    '-i', 'testsrc=size=160x90:rate=15', '-t', '30', '-c:v', 'libx264',
    '-profile:v', 'baseline', '-level:v', '3.0', '-pix_fmt', 'yuv420p',
    '-g', '15', '-movflags', 'empty_moov+frag_keyframe+default_base_moof', file,
  ]);
  clip = fs.readFileSync(file);
});

test('real host MSE keeps decoding through token renewal and recovers a closed connection', async ({ page }) => {
  const connections = [];
  await page.route('**/api/**', route => route.fulfill({ json: {} }));
  await page.routeWebSocket('**/fixture-mse*', socket => {
    connections.push(socket);
    socket.onMessage(() => {
      socket.send(JSON.stringify({ type: 'mse', value: 'video/mp4; codecs="avc1.42C01E"' }));
      socket.send(clip);
    });
  });
  await page.goto('/');
  const video = page.locator('video');
  await expect.poll(() => video.evaluate(element => element.currentTime)).toBeGreaterThan(.5);
  const before = await video.evaluate(element => ({ time: element.currentTime, source: element.currentSrc }));

  await page.getByRole('button', { name: 'Renovar credencial' }).click();
  await expect.poll(() => video.evaluate(element => element.currentTime)).toBeGreaterThan(before.time + .5);
  expect(await video.evaluate(element => element.currentSrc)).toBe(before.source);
  expect(connections).toHaveLength(1);

  connections[0].close({ code: 1011, reason: 'Controlled connection failure' });
  await expect.poll(() => connections.length).toBe(2);
  expect(connections[1].url()).toContain('media_token=renewed');
  await expect.poll(() => video.evaluate(element => element.currentTime)).toBeGreaterThan(.5);
  expect(await video.evaluate(element => element.currentSrc)).not.toBe(before.source);

  await page.getByRole('button', { name: 'Trocar fonte' }).click();
  await expect.poll(() => connections.length).toBe(3);
  expect(connections[2].url()).toContain('source=other');
  await expect.poll(() => video.evaluate(element => element.currentTime)).toBeGreaterThan(.5);

  await page.getByRole('button', { name: 'Alternar atividade' }).click();
  await expect.poll(() => video.evaluate(element => element.paused && element.getAttribute('src') === null)).toBe(true);
});

test('warmup refusal retries once and a later decoder failure starts a fresh session', async ({ page }) => {
  const connections = [];
  await page.route('**/api/**', route => route.fulfill({ json: {} }));
  await page.routeWebSocket('**/fixture-mse*', socket => {
    connections.push(socket);
    const warmup = connections.length === 1;
    socket.onMessage(() => {
      if (warmup) {
        socket.send(JSON.stringify({ type: 'error', value: 'source is unavailable' }));
        return;
      }
      socket.send(JSON.stringify({ type: 'mse', value: 'video/mp4; codecs="avc1.42C01E"' }));
      socket.send(clip);
    });
  });
  await page.goto('/');
  const video = page.locator('video');
  await expect.poll(() => video.evaluate(element => element.currentTime)).toBeGreaterThan(.5);
  expect(connections).toHaveLength(2);
  await video.evaluate(element => element.dispatchEvent(new Event('error')));
  await expect.poll(() => connections.length).toBe(3);
  await expect.poll(() => video.evaluate(element => element.currentTime)).toBeGreaterThan(.5);
});

test('MSE and HLS failure reports the JSMPEG transport that actually decoded frames', async ({ page }, testInfo) => {
  const video = execFileSync('ffmpeg', [
    '-hide_banner', '-loglevel', 'error', '-f', 'lavfi', '-i', 'testsrc=size=160x96:rate=25',
    '-t', '2', '-c:v', 'mpeg1video', '-pix_fmt', 'yuv420p', '-an', '-f', 'mpegts', 'pipe:1',
  ]);
  await page.route('**/api/**', route => route.fulfill({ json: {} }));
  await page.route('**/fixture-hls*', route => route.fulfill({ status: 503, body: 'Controlled HLS failure' }));
  await page.routeWebSocket('**/fixture-mse*', socket => {
    socket.onMessage(() => socket.send(JSON.stringify({ type: 'error', value: 'Controlled MSE failure' })));
  });
  await page.routeWebSocket('**/fixture-jsmpeg', socket => {
    socket.send(video);
  });
  await page.goto('/?fallback');
  await expect(page.locator('.streamsTileOverlayMeta').filter({ hasText: /JSMPEG fallback|Alternativa em uso: JSMPEG/i })).toBeVisible();
  await expect(page.locator('.streamsTileOverlayMeta').filter({ hasText: /HLS fallback/i })).toHaveCount(0);
  const canvas = page.locator('canvas').first();
  await expect.poll(() => canvas.evaluate(element => ({ width: element.width, height: element.height })) ).toEqual({ width: 160, height: 96 });
  await page.screenshot({ path: testInfo.outputPath('fallback-video.png'), fullPage: true });
  await page.getByRole('button', { name: /Advanced stream settings|Configurações avançadas/i }).click();
  await expect(page.getByText(/Each open session runs its own encoder|Cada sessão aberta executa seu próprio codificador/)).toBeVisible();
  await expect(page.getByText(/Controlled MSE failure/).first()).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath('fallback-desktop.png'), fullPage: true });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.screenshot({ path: testInfo.outputPath('fallback-mobile.png'), fullPage: true });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.keyboard.press('Tab');
  expect(await page.evaluate(() => document.activeElement !== document.body)).toBe(true);
});

for (const storedImages of [false, true]) {
  test(`stage result uses existing observation without replay; storage ${storedImages}`, async ({ page }, testInfo) => {
    const requests = [];
    let available = false;
    const picture = execFileSync('ffmpeg', ['-hide_banner', '-loglevel', 'error', '-f', 'lavfi', '-i', 'testsrc=size=160x96', '-frames:v', '1', '-f', 'image2pipe', '-c:v', 'mjpeg', 'pipe:1']);
    await page.route('**/api/**', route => {
      const request = route.request();
      requests.push({ method: request.method(), url: request.url() });
      const url = new URL(request.url());
      if (url.pathname === '/api/pipelines') return route.fulfill({ json: { pipelines: [{ name: 'observed', graph: { nodes: [{ id: 'detector', operator: 'vision.detect', config: { store_image: storedImages } }], edges: [] } }] } });
      if (url.pathname.includes('/images/')) return route.fulfill({ contentType: 'image/jpeg', body: picture });
      if (request.method() === 'DELETE') return route.fulfill({ status: 204 });
      return route.fulfill({ json: {
        session: 'observation-session', sequence: 1, revision: 'test', dropped: 0, deliveries: [],
        nodes: [{ node_id: 'detector', operator: 'vision.detect', state: 'analyzed', image_available: available, image_sequence: 1,
          expires_at: Date.now() / 1000 + 30, detections: [], visuals: [], reason: available ? null : 'image_unavailable',
          received_count: 1, produced_count: 1, filtered_count: 0, geometry: { width: 160, height: 96 }, frame: null }],
      } });
    });
    await page.goto('/?inspection');
    await page.getByRole('button', { name: 'Show analysis', exact: true }).click();
    await page.getByText('Operators and observed results', { exact: true }).click();
    await page.getByRole('button', { name: "View this stage's result" }).click();
    await expect(page.getByText(/No current image observed for this stage/)).toBeVisible();
    available = true;
    await expect(page.getByRole('img', { name: 'Analyzed frame' })).toBeVisible();
    await expect.poll(() => page.getByRole('img', { name: 'Analyzed frame' }).evaluate(image => image.naturalWidth)).toBe(160);
    await page.screenshot({ path: testInfo.outputPath('stage-result.png'), fullPage: true });
    await page.keyboard.press('Escape');
    await expect.poll(() => requests.filter(item => item.method === 'DELETE').length).toBeGreaterThan(0);
    expect(requests.filter(item => item.method === 'POST').every(item => item.url.endsWith('/inspection'))).toBe(true);
    expect(requests.some(item => item.url.includes('/preview/frame'))).toBe(false);
  });
}


test('camera settings distinguish decoder freshness and sanitized relay origin', async ({ page }, testInfo) => {
  const picture = execFileSync('ffmpeg', ['-hide_banner', '-loglevel', 'error', '-f', 'lavfi', '-i', 'testsrc=size=160x96', '-frames:v', '1', '-f', 'image2pipe', '-c:v', 'mjpeg', 'pipe:1']);
  const snapshots = [];
  await page.route('**/api/**', route => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith('/snapshot')) {
      snapshots.push(url);
      return route.fulfill({ contentType: 'image/jpeg', body: picture, headers: { 'X-Toposync-Snapshot-Frame-Age-Seconds': '0.2', 'X-Toposync-Snapshot-Freshness': 'decoder' } });
    }
    if (url.pathname === '/api/cameras/index') return route.fulfill({ json: { cameras: [{ id: 'synthetic', name: 'Synthetic source', sources: [] }] } });
    if (url.pathname === '/api/streams/publications') return route.fulfill({ json: [] });
    return route.fulfill({ json: { servers: [], cameras: [], compositions: [], pipelines: [], sources: [] } });
  });
  await page.goto('/?settings=camera');
  await page.getByRole('button', { name: /Synthetic source/ }).click();
  await expect(page.getByText('Configured origin (credentials and query hidden): rtsp://relay.invalid:8554/synthetic', { exact: true })).toBeVisible();
  const action = page.getByRole('button', { name: 'View current source', exact: true });
  await action.click();
  await expect(page.getByText(/New decoder frame; physical camera freshness is unverified/)).toBeVisible();
  await expect(page.getByText(/Frame age: [0-9]/)).toBeVisible();
  await expect(page.getByRole('img', { name: 'View current source' })).toBeVisible();
  expect(snapshots).toHaveLength(1);
  expect(snapshots[0].searchParams.get('freshness')).toBe('decoder');
  await page.screenshot({ path: testInfo.outputPath('source-desktop.png'), fullPage: false });
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.getByRole('dialog', { name: 'View current source' }).getByRole('status')).toHaveCSS('white-space', 'normal');
  expect(await page.getByRole('dialog', { name: 'View current source' }).getByRole('status').evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
  await page.screenshot({ path: testInfo.outputPath('source-mobile.png'), fullPage: false });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.keyboard.press('Tab');
  expect(await page.evaluate(() => document.activeElement?.closest('[role="dialog"]') !== null)).toBe(true);
  await page.keyboard.press('Escape');
  await expect(page.getByRole('img', { name: 'View current source' })).toHaveCount(0);
});

test('encoder settings render functional failures and separate JSMPEG session cost', async ({ page }, testInfo) => {
  await page.route('**/api/**', route => {
    const pathname = new URL(route.request().url()).pathname;
    if (pathname.endsWith('/runtime/encoders')) return route.fulfill({ json: { states: [], outputs: [], probes: [
      { encoder: 'h264_nvenc', advertised: true, tested: true, usable: false, error: 'Cannot load libcuda.so.1', checked_at_unix: 1792440000 },
      { encoder: 'h264_qsv', advertised: false, tested: false, usable: false, error: null, checked_at_unix: 1792440000 },
      { encoder: 'h264_videotoolbox', advertised: true, tested: true, usable: true, error: null, checked_at_unix: 1792440000 },
    ] } });
    if (pathname.endsWith('/jsmpeg/status')) return route.fulfill({ json: { running_session_count: 2, sessions_by_transmission: { synthetic: 2 }, frames_encoded: 120, bytes_sent: 64000, warnings: [], last_error: null } });
    if (pathname.endsWith('/engine/status')) return route.fulfill({ json: { running: false, ports: {}, urls: {}, warnings: [] } });
    if (pathname.endsWith('/transmissions') || pathname.endsWith('/live-views')) return route.fulfill({ json: [] });
    return route.fulfill({ json: { status: 'ok', stale_after_seconds: 10, placeholder_after_seconds: 30, engine: {}, pipelines: [], items: [], outputs: [], transmissions: [], servers: [], cameras: [], profiles: [] } });
  });
  await page.goto('/?settings=encoder');
  await page.getByRole('tab', { name: 'Advanced', exact: true }).click();
  await expect(page.getByText(/Each open JSMPEG session runs its own encoder/)).toBeVisible();
  await expect(page.getByText(/Cannot load libcuda.so.1/)).toBeVisible();
  await expect(page.getByText(/Functional test passed/)).toBeVisible();
  await expect(page.getByText(/Not advertised/)).toBeVisible();
  await expect(page.getByText(/inference CUDA/)).toBeVisible();
  await page.getByText(/Cannot load libcuda.so.1/).scrollIntoViewIfNeeded();
  await page.screenshot({ path: testInfo.outputPath('encoder-desktop.png'), fullPage: false });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.getByText(/Cannot load libcuda.so.1/).scrollIntoViewIfNeeded();
  await page.screenshot({ path: testInfo.outputPath('encoder-mobile.png'), fullPage: false });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.keyboard.press('Tab');
  expect(await page.evaluate(() => document.activeElement !== document.body)).toBe(true);
});


test('healthy writer cannot keep failed browser HLS in warmup indefinitely', async ({ page }, testInfo) => {
  const video = execFileSync('ffmpeg', ['-hide_banner', '-loglevel', 'error', '-f', 'lavfi', '-i', 'testsrc=size=160x96:rate=25', '-t', '2', '-c:v', 'mpeg1video', '-pix_fmt', 'yuv420p', '-an', '-f', 'mpegts', 'pipe:1']);
  let hlsRequests = 0;
  let sessions = 0;
  await page.clock.install();
  await page.route('**/api/**', route => route.fulfill({ json: {} }));
  await page.route('**/fixture-hls*', route => { hlsRequests++; return route.abort('failed'); });
  await page.routeWebSocket('**/fixture-jsmpeg', socket => { sessions++; socket.send(video); });
  await page.goto('/?warmup');
  await expect.poll(() => hlsRequests).toBeGreaterThan(0);
  expect(sessions).toBe(0);
  await page.getByRole('button', { name: 'Advanced stream settings' }).click();
  await expect(page.locator('.streamsAdvancedDetailRow').filter({ hasText: 'Active transport' }).locator('.streamsAdvancedDetailValue')).toHaveText('-');
  await page.keyboard.press('Escape');
  await page.clock.fastForward(13000);
  await expect.poll(() => sessions).toBe(1);
  await expect(page.locator('.streamsTileOverlayMeta').filter({ hasText: /JSMPEG fallback/i })).toBeVisible();
  await expect.poll(() => page.locator('canvas').first().evaluate(canvas => canvas.width)).toBe(160);
  await page.getByRole('button', { name: 'Advanced stream settings' }).click();
  await expect(page.locator('.streamsAdvancedDetailRow').filter({ hasText: 'Active transport' }).locator('.streamsAdvancedDetailValue')).toHaveText('JSMPEG');
  await expect(page.getByText('Internal stream health', { exact: true })).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath('bounded-warmup.png'), fullPage: true });
});
