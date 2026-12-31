const { test, expect } = require("@playwright/test");
const selectionRevision = "a".repeat(64);

const NOTIFICATIONS = [
  {
    id: "notif-one",
    type: "security.event",
    title: "First realtime notification",
    description: "First detail",
    priority: "high",
    createdAt: "2026-06-28T10:00:00.000Z",
    updatedAt: "2026-06-28T10:00:00.000Z",
    payload: { priority: "high", status: "open", data: { camera_id: "door" } },
  },
  {
    id: "notif-two",
    type: "security.event",
    title: "Second realtime notification",
    description: "Second detail",
    priority: "high",
    createdAt: "2026-06-28T10:01:00.000Z",
    updatedAt: "2026-06-28T10:01:00.000Z",
    payload: { priority: "high", status: "open", data: { camera_id: "door" } },
  },
];

async function mockNotificationsApi(page) {
  await page.route(/\/api\/notifications\/count(?:\?.*)?$/, async (route) => {
    await route.fulfill({
      json: {
        total: NOTIFICATIONS.length,
        by_priority: { low: 0, medium: 0, high: NOTIFICATIONS.length },
        unread_total: 0,
        unread_by_priority: { low: 0, medium: 0, high: 0 },
      },
    });
  });

  await page.route(/\/api\/notifications\/[^/]+$/, async (route) => {
    const url = new URL(route.request().url());
    const notificationId = decodeURIComponent(url.pathname.split("/").pop() || "");
    if (notificationId === "count") return route.fallback();
    const notification = NOTIFICATIONS.find((item) => item.id === notificationId);
    if (!notification) {
      await route.fulfill({ status: 404, json: { detail: "Unknown notification" } });
      return;
    }
    await route.fulfill({ json: notification });
  });

  await page.route(/\/api\/notifications(?:\?.*)?$/, async (route) => {
    await route.fulfill({ json: { notifications: NOTIFICATIONS, next_cursor: null } });
  });
}

const now = Date.parse("2026-06-28T10:02:00Z");
test.beforeEach(async ({ page }) => {
  await page.clock.setFixedTime(now);
  // A rolling period follows the server clock, even when the browser clock is fixed.
  await page.route("**/api/auth/status", route => route.fulfill({ json: {
    mode: "bypass", authenticated: true, requires_setup: false, server_time: now / 1000,
  } }));
  await page.route("**/api/compositions", route => route.fulfill({ json: {
    active_composition_id: "ground", compositions: [{ id: "ground", name: "Ground floor" }], first_space_pending: false,
  } }));
  await page.route("**/api/composition", route => route.fulfill({ json: { id: "ground", name: "Ground floor", elements: [] } }));
  await page.route("**/api/notifications/viewed/selection?**", route => route.fulfill({ json: { viewed: true } }));
  await page.addInitScript(() => {
    localStorage.setItem("toposync.locale", "en");
    localStorage.setItem("toposync.theme", "default");
    if (!localStorage.getItem("toposync.render_mode.v1")) localStorage.setItem("toposync.render_mode.v1", "2d");

    window.__toposyncEventSourceEvents = [];
    window.__toposyncEventSources = [];
    class MockEventSource {
      static CONNECTING = 0;
      static OPEN = 1;
      static CLOSED = 2;

      constructor(url) {
        this.url = String(url);
        window.__toposyncEventSources.push(this);
        this.readyState = MockEventSource.CONNECTING;
        this.onopen = null;
        this.onmessage = null;
        this.onerror = null;
        window.__toposyncEventSourceEvents.push({ kind: "open", url: this.url });
        setTimeout(() => {
          if (this.readyState === MockEventSource.CLOSED) return;
          this.readyState = MockEventSource.OPEN;
          if (typeof this.onopen === "function") this.onopen(new Event("open"));
        }, 0);
      }

      addEventListener() {}

      removeEventListener() {}

      close() {
        if (this.readyState === MockEventSource.CLOSED) return;
        this.readyState = MockEventSource.CLOSED;
        window.__toposyncEventSourceEvents.push({ kind: "close", url: this.url });
      }
    }
    window.EventSource = MockEventSource;
  });
});

test("main screen keeps global and selected-notification SSE separate", async ({ page }) => {
  await mockNotificationsApi(page);

  await page.goto("/");
  await expect(page.getByText("First realtime notification")).toBeVisible();
  await expect(page.getByText("Second realtime notification")).toBeVisible();
  await expect(page.locator(".notificationCard.isActive")).toHaveCount(0);
  const streams = await page.evaluate(() => window.__toposyncEventSourceEvents);
  expect(streams.some(event => /\/api\/notifications\/[^/]+\/stream/.test(event.url))).toBe(false);
  await page.locator(".notificationCard", { hasText: "Second realtime notification" }).click();

  await page.waitForFunction(() => {
    const events = window.__toposyncEventSourceEvents || [];
    return (
      events.some((event) => event.kind === "open" && /\/api\/notifications\/stream(?:\?.*)?$/.test(event.url)) &&
      events.some((event) => event.kind === "open" && /\/api\/notifications\/notif-two\/stream(?:\?.*)?$/.test(event.url))
    );
  });

  await page.locator(".notificationCard", { hasText: "First realtime notification" }).click();

  await page.waitForFunction(() => {
    const events = window.__toposyncEventSourceEvents || [];
    return (
      events.some((event) => event.kind === "close" && /\/api\/notifications\/notif-two\/stream(?:\?.*)?$/.test(event.url)) &&
      events.some((event) => event.kind === "open" && /\/api\/notifications\/notif-one\/stream(?:\?.*)?$/.test(event.url))
    );
  });

  const events = await page.evaluate(() => window.__toposyncEventSourceEvents);
  const globalOpens = events.filter((event) => event.kind === "open" && /\/api\/notifications\/stream(?:\?.*)?$/.test(event.url));
  const globalCloses = events.filter((event) => event.kind === "close" && /\/api\/notifications\/stream(?:\?.*)?$/.test(event.url));
  const detailOpens = events.filter((event) => event.kind === "open" && /\/api\/notifications\/[^/]+\/stream(?:\?.*)?$/.test(event.url));

  expect(globalOpens).toHaveLength(1);
  expect(globalCloses).toHaveLength(0);
  expect(detailOpens.map((event) => event.url).join("\n")).toContain("/api/notifications/notif-two/stream");
  expect(detailOpens.map((event) => event.url).join("\n")).toContain("/api/notifications/notif-one/stream");
});

test("narrow notifications keep wide and tall evidence intact in groups, cards and details", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 690 });
  await mockNotificationsApi(page);
  const records = NOTIFICATIONS.map(({ id }) => ({
    ...NOTIFICATIONS[0], id, viewed: true, imageUrl: "/files/test/wide.jpg",
    payload: { ...NOTIFICATIONS[0].payload, pipeline_name: "entry",
      stored_images: { main: [{ rel_path: "test/wide.jpg" }, { rel_path: "test/tall.jpg" }] } },
  }));
  await page.route(/\/api\/notifications(?:\?.*)?$/, route => route.fulfill({ json: { notifications: records, next_cursor: null } }));
  await page.route("**/api/notifications/notif-*", route => {
    const record = records.find(item => route.request().url().endsWith(item.id));
    return record ? route.fulfill({ json: record }) : route.fallback();
  });
  await page.route("**/files/test/*.jpg*", route => {
    const [width, height] = route.request().url().includes("tall") ? [80, 640] : [640, 80];
    return route.fulfill({ contentType: "image/svg+xml",
      body: `<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}"><rect width="100%" height="100%" fill="teal"/></svg>` });
  });
  await page.goto("/");
  await page.locator(".notificationsToggleButton").click();
  const summary = page.locator(".repeatedAlerts summary");
  await expect(summary.locator("img")).toHaveCSS("object-fit", "contain");
  await summary.click();
  const card = page.locator(".notificationCard").first();
  await expect(card.locator("img")).toHaveJSProperty("naturalWidth", 640);
  await expect(card.locator("img")).toHaveCSS("object-fit", "contain");
  await card.click();
  const photo = page.locator(".notificationGalleryImage");
  const strip = page.locator(".notificationGalleryThumbButton");
  await expect(photo).toHaveJSProperty("naturalWidth", 640);
  await expect(photo).toHaveCSS("object-fit", "contain");
  await expect(strip).toHaveCount(2);
  await expect(strip.last().locator("img")).toHaveCSS("object-fit", "contain");
  const nextPosition = () => page.locator(".notificationGalleryNav").last().evaluate(button => button.offsetTop);
  const initialPosition = await nextPosition();
  await strip.last().click();
  await expect(photo).toHaveJSProperty("naturalHeight", 640);
  expect(await nextPosition()).toBe(initialPosition);
  expect(await page.locator(".notificationGalleryStage").evaluate(stage =>
    stage.scrollWidth === stage.clientWidth && stage.querySelector("img").clientWidth === stage.clientWidth)).toBe(true);
});

test("notification details keep their subject while new events arrive after idle", async ({ page }) => {
  await mockNotificationsApi(page);
  await page.goto("/");
  await page.locator(".notificationCard", { hasText: NOTIFICATIONS[0].title }).click();
  await page.getByRole("button", { name: "Open selected notification details" }).click();
  const dialog = page.getByRole("dialog", { name: "Notification details" });
  await expect(dialog.getByText(NOTIFICATIONS[0].title, { exact: true })).toBeVisible();

  await page.clock.setFixedTime(now + 13_000);
  await page.evaluate(notification => {
    const stream = window.__toposyncEventSources.find(source => /\/api\/notifications\/stream$/.test(source.url));
    stream.onmessage(new MessageEvent("message", { data: JSON.stringify({ op: "insert", notification }) }));
    return new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  }, NOTIFICATIONS[1]);
  await expect(dialog.getByText(NOTIFICATIONS[0].title, { exact: true })).toBeVisible();
  await expect(dialog.getByText(NOTIFICATIONS[1].title, { exact: true })).toHaveCount(0);

  await page.evaluate(notification => {
    const stream = window.__toposyncEventSources.find(source => /\/api\/notifications\/stream$/.test(source.url));
    stream.onmessage(new MessageEvent("message", { data: JSON.stringify({ op: "update", notification }) }));
  }, { ...NOTIFICATIONS[0], description: "Updated first detail" });
  await expect(dialog.getByText("Updated first detail", { exact: true })).toBeVisible();

  await dialog.getByRole("button", { name: "Close", exact: true }).click();
  await page.clock.setFixedTime(now + 26_000);
  await page.evaluate(notification => {
    const stream = window.__toposyncEventSources.find(source => /\/api\/notifications\/stream$/.test(source.url));
    stream.onmessage(new MessageEvent("message", { data: JSON.stringify({ op: "insert", notification }) }));
  }, NOTIFICATIONS[1]);
  await expect(page.locator(".notificationCard.isActive")).toHaveText(new RegExp(NOTIFICATIONS[0].title));
});

for (const recovery of ["reconnect", "disconnect", "overflow"]) {
  test(`notification history recovers missed inserts after ${recovery}`, async ({ page }) => {
    await mockNotificationsApi(page);
    let current = [NOTIFICATIONS[0]];
    let countReads = 0;
    await page.route(/\/api\/notifications\/count(?:\?.*)?$/, route => {
      countReads++;
      return route.fulfill({ json: { total: current.length,
        by_priority: { low: 0, medium: 0, high: current.length },
        unread_total: 0, unread_by_priority: { low: 0, medium: 0, high: 0 } } });
    });
    await page.route(/\/api\/notifications(?:\?.*)?$/, route =>
      route.fulfill({ json: { notifications: current, next_cursor: null } }));
    await page.goto("/");
    await expect(page.getByText("First realtime notification")).toBeVisible();
    await expect(page.getByText("Second realtime notification")).toHaveCount(0);
    const before = countReads;
    current = NOTIFICATIONS;
    await page.evaluate(kind => {
      const stream = window.__toposyncEventSources.find(source => /\/api\/notifications\/stream$/.test(source.url));
      if (kind === "reconnect") stream.onopen(new Event("open"));
      else if (kind === "disconnect") stream.onerror(new Event("error"));
      else stream.onmessage(new MessageEvent("message", { data: JSON.stringify({ op: "resync" }) }));
    }, recovery);
    await expect(page.getByText("Second realtime notification")).toBeVisible();
    await expect.poll(() => countReads).toBeGreaterThan(before);
    await page.screenshot({ path: test.info().outputPath(`recovery-${recovery}.png`) });
  });
}

test("server-resolved history refreshes low-priority inserts and updates without reconnecting", async ({ page }) => {
  await mockNotificationsApi(page);
  const low = NOTIFICATIONS.map(item => ({...item,priority:'low',payload:{...item.payload,priority:'low'}}));
  let current = [low[0]];
  await page.route(/\/api\/notifications(?:\?.*)?$/, route => route.fulfill({json:{notifications:current,next_cursor:null,
    search:{mode:'literal',status:'ready',time_range:{timezone:'America/Sao_Paulo',created_after:1,created_before:2,basis:'notification_created_at',expression:'hoje'}}}}));
  await page.goto('/');
  await expect(page.getByText('First realtime notification')).toBeVisible();
  current = low;
  await page.evaluate(notification => {
    const stream=window.__toposyncEventSources.find(source=>/\/api\/notifications\/stream$/.test(source.url));
    stream.onmessage(new MessageEvent('message',{data:JSON.stringify({op:'insert',notification})}));
  },low[1]);
  await expect(page.getByText('Second realtime notification')).toBeVisible();
  current = [low[1]];
  await page.evaluate(notification => {
    const stream=window.__toposyncEventSources.find(source=>/\/api\/notifications\/stream$/.test(source.url));
    stream.onmessage(new MessageEvent('message',{data:JSON.stringify({op:'update',notification})}));
  },{...low[0],description:'No longer in the selected period'});
  await expect(page.locator('.notificationCard',{hasText:'First realtime notification'})).toHaveCount(0);
  await expect(page.locator('.notificationCard',{hasText:'Second realtime notification'})).toHaveCount(1);
});

test("object category selector uses the extension route and refreshes on events", async ({ page }) => {
  await mockNotificationsApi(page);
  let reads = 0;
  await page.route(/\/api\/vision\/history\/notifications\?.*/, route => {
    expect(new URL(route.request().url()).searchParams.get('category')).toBe('dog');
    reads++;
    return route.fulfill({json:{notifications:[NOTIFICATIONS[0]],next_cursor:null,search:{mode:'literal',status:'ready'}}});
  });
  await page.goto('/');
  await page.getByRole('button',{name:'Search events',exact:true}).click();
  await page.getByRole('combobox',{name:'Detected object',exact:true}).selectOption('dog');
  await expect.poll(() => reads).toBeGreaterThan(0);
  const before = reads;
  await page.evaluate(notification => {
    const stream=window.__toposyncEventSources.find(source=>/\/api\/notifications\/stream$/.test(source.url));
    stream.onmessage(new MessageEvent('message',{data:JSON.stringify({op:'update',notification})}));
  },NOTIFICATIONS[0]);
  await expect.poll(() => reads).toBeGreaterThan(before);
  await page.screenshot({path:test.info().outputPath('category-filter.png')});
});

test("semantic history signals changes without repeating inference automatically", async ({ page }) => {
  await mockNotificationsApi(page);
  let reads = 0;
  await page.route(/\/api\/ai\/history\/search\?.*/, route => {
    reads++;
    return route.fulfill({json:{notifications:[NOTIFICATIONS[0]],next_cursor:null,search:{mode:'semantic_text',status:'ready'}}});
  });
  await page.goto('/');
  await page.getByRole('button',{name:'Search events',exact:true}).click();
  await page.getByRole('searchbox',{name:'Search',exact:true}).fill('person');
  await page.getByRole('combobox',{name:'Search in',exact:true}).selectOption('text');
  await expect.poll(() => reads).toBeGreaterThan(0);
  await page.getByRole('dialog').getByRole('button',{name:'Close',exact:true}).click();
  const before = reads;
  await page.evaluate(notification => {
    const stream=window.__toposyncEventSources.find(source=>/\/api\/notifications\/stream$/.test(source.url));
    stream.onmessage(new MessageEvent('message',{data:JSON.stringify({op:'insert',notification})}));
  },NOTIFICATIONS[1]);
  await expect(page.getByText('There are new or updated events.')).toBeVisible();
  await page.waitForTimeout(800);
  expect(reads).toBe(before);
  await page.getByRole('button',{name:'Refresh results',exact:true}).click();
  await expect.poll(() => reads).toBeGreaterThan(before);
});

test("reset clears an unapplied custom period and its validation error", async ({ page }) => {
  await mockNotificationsApi(page);
  await page.goto('/');
  await page.getByRole('button', { name: 'Search events', exact: true }).click();
  const period = page.getByRole('combobox', { name: 'Period', exact: true });
  await period.selectOption('custom');
  await page.getByLabel('Start date', { exact: true }).fill('2026-06-29');
  await page.getByLabel('End date (inclusive)', { exact: true }).fill('2026-06-28');
  await page.getByRole('button', { name: 'Apply interval', exact: true }).click();
  await expect(page.getByRole('alert')).toBeVisible();
  await page.getByRole('button', { name: 'Reset to defaults', exact: true }).click();
  await expect(period).toHaveValue('1h');
  await expect(page.getByRole('alert')).toHaveCount(0);
  await period.selectOption('custom');
  await expect(page.getByLabel('Start date', { exact: true })).toHaveValue('');
  await expect(page.getByLabel('End date (inclusive)', { exact: true })).toHaveValue('');
});

test("period-only history keeps both pages during realtime updates and excludes other days", async ({ page }) => {
  await mockNotificationsApi(page);
  const notifications = Array.from({ length: 80 }, (_, index) => ({
    ...NOTIFICATIONS[0], id: `period-${index}`, title: `Period event ${index}`,
    createdAt: new Date(Date.UTC(2026, 5, 28, 10, index)).toISOString(),
  }));
  let reads = 0;
  await page.route(/\/api\/notifications(?:\?.*)?$/, route => {
    reads++;
    const params = new URL(route.request().url()).searchParams;
    const next = params.has('before');
    return route.fulfill({ json: { notifications: notifications.slice(next ? 0 : 40, next ? 40 : 80),
      next_cursor: next ? null : Date.parse(notifications[40].createdAt) / 1000 } });
  });
  await page.goto('/');
  await page.getByRole('button', { name: 'Search events', exact: true }).click();
  await page.getByRole('combobox', { name: 'Period', exact: true }).selectOption('custom');
  await page.getByLabel('Start date', { exact: true }).fill('2026-06-28');
  await page.getByLabel('End date (inclusive)', { exact: true }).fill('2026-06-28');
  await page.getByRole('button', { name: 'Apply interval', exact: true }).click();
  await page.getByRole('dialog').getByRole('button', { name: 'Close', exact: true }).click();
  const list = page.locator('.railScroll').filter({ has: page.locator('.notificationCard') });
  await list.hover();
  await page.mouse.wheel(0, 10000);
  await expect(page.locator('.notificationCard')).toHaveCount(80);
  const before = reads;
  await page.evaluate(items => {
    const stream = window.__toposyncEventSources.find(source => /\/api\/notifications\/stream$/.test(source.url));
    for (const notification of items) {
      stream.onmessage(new MessageEvent('message', { data: JSON.stringify({ op: 'update', notification }) }));
    }
  }, [
    { ...notifications[0], title: 'Updated older page event' },
    { ...notifications[0], id: 'in-period', title: 'New in-period event' },
    { ...notifications[0], id: 'outside-period', title: 'Outside period event', createdAt: '2026-06-27T10:00:00Z' },
  ]);
  await expect(page.getByText('Updated older page event', { exact: true })).toHaveCount(1);
  await expect(page.getByText('New in-period event', { exact: true })).toHaveCount(1);
  await page.waitForTimeout(800);
  await expect(page.locator('.notificationCard')).toHaveCount(81);
  await expect(page.getByText('Outside period event', { exact: true })).toHaveCount(0);
  expect(reads).toBe(before);
});

async function receiveNotification(page, notification) {
  await page.evaluate(item => {
    const stream = window.__toposyncEventSources.find(source => /\/api\/notifications\/stream$/.test(source.url));
    stream.onmessage(new MessageEvent("message", { data: JSON.stringify({ op: "insert", notification: item }) }));
  }, notification);
}

test("reconnecting restores focus only after a successful read and respects a revoked grant", async ({ page }) => {
  await mockNotificationsApi(page);
  const selected = NOTIFICATIONS[0];
  const card = page.locator(".notificationCard", { hasText: selected.title });
  const stream = async event => page.evaluate(name => {
    const global = window.__toposyncEventSources.find(source => /\/api\/notifications\/stream$/.test(source.url));
    global["on" + name](new Event(name));
  }, event);
  const reconnect = async () => {
    let read;
    await page.route("**/api/notifications/notif-one", route => { read = route; }, { times: 1 });
    await stream("error");
    await expect(page.locator(".clearNotificationFocus")).toHaveCount(0);
    await stream("open");
    await expect.poll(() => Boolean(read)).toBe(true);
    await expect(page.locator(".clearNotificationFocus")).toHaveCount(0);
    return read;
  };
  await page.goto("/");
  const select = async () => {
    const response = page.waitForResponse("**/api/notifications/notif-one");
    await card.click();
    await response;
    await expect(card).toHaveAttribute("aria-pressed", "true");
  };
  await select();
  const allowed = await reconnect();
  await allowed.fulfill({ json: selected });
  await expect(card).toHaveAttribute("aria-pressed", "true");
  await expect(page.locator(".clearNotificationFocus")).toBeVisible();

  const superseded = await reconnect();
  const otherCard = page.locator(".notificationCard", { hasText: NOTIFICATIONS[1].title });
  await otherCard.click();
  await superseded.fulfill({ json: selected });
  await expect(otherCard).toHaveAttribute("aria-pressed", "true");

  await select();
  await page.route(/\/api\/notifications\?/, route => route.fulfill({ json: { notifications: [NOTIFICATIONS[1]] } }));
  const denied = await reconnect();
  await denied.fulfill({ status: 403 });
  await expect(page.locator(".railScroll > .notificationCard")).toHaveCount(1);
  await expect(page.locator(".clearNotificationFocus")).toHaveCount(0);
  await expect(page.getByText(selected.title)).toHaveCount(0);
});

test("reading an earlier alert survives a different alert crossing the rolling cutoff", async ({ page }) => {
  await mockNotificationsApi(page);
  const older = { ...NOTIFICATIONS[0], createdAt: new Date(now - 3_700_000).toISOString(), viewed: false };
  const current = { ...NOTIFICATIONS[1], createdAt: new Date(now - 3_599_000).toISOString(), viewed: false };
  await page.route(/\/api\/notifications\?/, route => {
    const inPeriod = new URL(route.request().url()).searchParams.has("created_after");
    return route.fulfill({ json: { notifications: [inPeriod ? current : older] } });
  });
  await page.route("**/api/notifications/notif-one", route => route.fulfill({ json: older }));
  await page.goto("/");
  const outside = page.locator(".outsideNotifications .notificationCard");
  const alert = outside.filter({ hasText: older.title });
  await expect(alert.locator(".alertUnread")).toHaveCount(1);
  await alert.click();
  await page.getByRole("button", { name: "Open selected notification details" }).click();
  await page.getByRole("dialog", { name: "Notification details" }).getByRole("button", { name: "Close", exact: true }).click();
  await page.locator(".clearNotificationFocus").click();
  await expect(alert.locator(".alertUnread")).toHaveCount(0);
  await page.clock.setFixedTime(now + 2000);
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect(outside).toHaveCount(2);
  await expect(alert.locator(".alertUnread")).toHaveCount(0);
  await expect(outside.locator(".alertUnread")).toHaveCount(1);
});

for (const order of ["page first", "write first", "page expires before write"]) test(`bulk reading reconciles a concurrent stale page (${order})`, async ({ page }) => {
  await mockNotificationsApi(page);
  const records = NOTIFICATIONS.map((item, index) => ({ ...item, viewed: false, seq: 40 + index }));
  records[0].createdAt = new Date(now - 3_599_000).toISOString();
  let outsideLoaded = false;
  let pageRequest;
  let writeRequest;
  let marked = false;
  await page.route(/\/api\/notifications\?/, route => {
    const params = new URL(route.request().url()).searchParams;
    if (params.has("before")) { pageRequest = route; return; }
    if (!params.has("created_after")) {
      outsideLoaded = true;
      return route.fulfill({ json: { notifications: [] } });
    }
    return route.fulfill({ json: { notifications: [records[1]], next_cursor: 41 } });
  });
  await page.route(/\/api\/notifications\/count\?/, route => {
    const start = Number(new URL(route.request().url()).searchParams.get("created_after"));
    const total = records.filter(item => Date.parse(item.createdAt) / 1000 >= start).length;
    return route.fulfill({ json: { total, unread_total: marked ? 0 : total, through_seq: 41, selection_revision: selectionRevision } });
  });
  await page.route("**/api/notifications/viewed/selection?**", route => { writeRequest = route; });
  await page.goto("/");
  await expect(page.getByText("2 in this period · 2 not viewed")).toBeVisible();
  // Pointer input also enables automatic pagination when the sentinel is visible.
  // Keep both requests under the test's control while exercising keyboard activation.
  await page.getByRole("button", { name: "Mark results as viewed" }).press("Enter");
  await expect.poll(() => Boolean(writeRequest)).toBe(true);
  await page.getByRole("button", { name: "Load more alerts" }).press("Enter");
  await expect.poll(() => Boolean(pageRequest)).toBe(true);
  const finishPage = async () => {
    await pageRequest.fulfill({ json: { notifications: [records[0]], next_cursor: null } });
    await expect(page.locator(".railScroll > .notificationCard")).toHaveCount(2);
  };
  const finishWrite = async () => {
    marked = true;
    await writeRequest.fulfill({ json: { viewed: true } });
    const total = order === "page expires before write" ? 1 : 2;
    await expect(page.getByText(`${total} in this period · 0 not viewed`)).toBeVisible();
  };
  if (order === "write first") {
    await finishWrite();
    await finishPage();
  } else {
    await finishPage();
    if (order === "page expires before write") {
      await expect.poll(() => outsideLoaded).toBe(true);
      await page.clock.setFixedTime(now + 2000);
      await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
      await expect(page.locator(".outsideNotifications .notificationCard")).toHaveCount(1);
    }
    await finishWrite();
  }
  await expect(page.locator(".notificationCard")).toHaveCount(2);
  await expect(page.locator(".notificationCard .alertUnread")).toHaveCount(0);
});

test("only a detail reads one notice and bulk reading uses the displayed count snapshot", async ({ page }) => {
  await mockNotificationsApi(page);
  const records = NOTIFICATIONS.map((item, index) => ({ ...item, viewed: false, seq: 40 + index }));
  await page.addInitScript(() => localStorage.setItem("toposync.notifications_filter.v2", JSON.stringify({
    priorities: ["high"], types: ["security.event"], query: "realtime", dataFilter: { camera_id: "door" },
  })));
  let lastSelection;
  let failBulk = true;
  const writes = [];
  await page.route(/\/api\/notifications(?:\?.*)?$/, route => route.fulfill({ json: { notifications: records, next_cursor: 40 } }));
  await page.route(/\/api\/notifications\/count\?/, route => {
    lastSelection = Object.fromEntries(new URL(route.request().url()).searchParams);
    const unread = records.filter(item => !item.viewed).length;
    return route.fulfill({ json: { total: records.length, unread_total: unread, through_seq: 41, selection_revision: selectionRevision,
      by_priority: { high: records.length }, unread_by_priority: { high: unread } } });
  });
  await page.route(/\/api\/notifications\/viewed(?:\/selection)?(?:\?.*)?$/, route => {
    const url = new URL(route.request().url());
    expect(url.pathname).toBe("/api/notifications/viewed/selection");
    expect(route.request().method()).toBe("POST");
    const params = Object.fromEntries(url.searchParams);
    writes.push(params);
    if (params.notification_id) records.find(item => item.id === params.notification_id).viewed = true;
    else if (failBulk) return route.fulfill({ status: 503 });
    else records.forEach(item => { item.viewed = true; });
    return route.fulfill({ json: { viewed: true } });
  });
  await page.goto("/");
  const first = page.locator(".notificationCard", { hasText: NOTIFICATIONS[0].title });
  await expect(page.getByText("2 in this period · 2 not viewed")).toBeVisible();
  await expect(page.getByRole("button", { name: "Load more alerts" })).toHaveCount(0);
  await first.click();
  await expect(first.getByRole("img", { name: "Not viewed" })).toBeVisible();
  expect(writes).toEqual([]);
  await page.getByRole("button", { name: "Open selected notification details" }).click();
  await expect.poll(() => writes).toEqual([{ notification_id: "notif-one" }]);
  const dialog = page.getByRole("dialog", { name: "Notification details" });
  await dialog.getByRole("button", { name: "Close", exact: true }).click();
  await expect(first.getByRole("img", { name: "Not viewed" })).toHaveCount(0);
  await expect(page.getByText("2 in this period · 1 not viewed")).toBeVisible();
  expect(lastSelection).toEqual({
    include_through_seq: "true", created_after: String(now / 1000 - 3600), created_before: String(now / 1000),
    priority: "high", type: "security.event", query: "realtime", data_filter: JSON.stringify({ camera_id: "door" }),
  });
  const { include_through_seq, ...selection } = lastSelection;
  await page.clock.setFixedTime(now + 60_000);
  const bulk = page.getByRole("button", { name: "Mark results as viewed" });
  await bulk.click();
  await expect(page.getByText("Could not mark as viewed. Try again.")).toBeVisible();
  await expect(page.getByRole("img", { name: "Not viewed" })).toHaveCount(1);
  failBulk = false;
  await bulk.click();
  await expect(page.getByText("2 in this period · 0 not viewed")).toBeVisible();
  await expect(page.getByRole("img", { name: "Not viewed" })).toHaveCount(0);
  expect(writes).toEqual([{ notification_id: "notif-one" }, ...Array(2).fill({ ...selection, through_seq: "41", selection_revision: selectionRevision })]);
});

test("bulk reading stays unavailable when the server cannot confirm a selection revision", async ({ page }) => {
  await mockNotificationsApi(page);
  await page.route(/\/api\/notifications\/count\?/, route => route.fulfill({
    json: { total: 2, unread_total: 2, through_seq: 41 },
  }));
  await page.goto("/");
  await expect(page.getByText("2 in this period · 2 not viewed")).toBeVisible();
  await expect(page.getByRole("button", { name: "Mark results as viewed" })).toHaveCount(0);
});

test("a changed bulk selection recounts and requires explicit confirmation again", async ({ page }) => {
  await mockNotificationsApi(page);
  const revisions = [selectionRevision, "b".repeat(64)];
  const writes = [];
  const records = NOTIFICATIONS.map((item, index) => ({ ...item, viewed: false, seq: 40 + index }));
  await page.route(/\/api\/notifications\?/, route => route.fulfill({ json: { notifications: records } }));
  await page.route(/\/api\/notifications\/count\?/, route => {
    const total = writes.length ? 2 : 1;
    return route.fulfill({ json: { total, unread_total: writes.length === 2 ? 0 : total,
      through_seq: 41, selection_revision: revisions[writes.length ? 1 : 0] } });
  });
  await page.route("**/api/notifications/viewed/selection?**", route => {
    writes.push(new URL(route.request().url()).searchParams.get("selection_revision"));
    if (writes.length === 1) return route.fulfill({ status: 409, json: { detail: { code: "notification_selection_changed" } } });
    return route.fulfill({ json: { viewed: true } });
  });
  await page.goto("/");
  const bulk = page.getByRole("button", { name: "Mark results as viewed" });
  const conflict = page.getByText(/The results changed\. Nothing was marked as viewed/);
  await expect(page.getByText("1 in this period · 1 not viewed")).toBeVisible();
  await bulk.click();
  await expect(conflict).toBeVisible();
  await expect(page.getByText("2 in this period · 2 not viewed")).toBeVisible();
  await expect(page.getByRole("img", { name: "Not viewed" })).toHaveCount(2);
  await expect(bulk).toBeEnabled();
  expect(writes).toEqual([selectionRevision]);
  await bulk.press("Enter");
  await expect(page.getByText("2 in this period · 0 not viewed")).toBeVisible();
  await expect(conflict).toHaveCount(0);
  expect(writes).toEqual(revisions);
});

for (const action of ["close", "center"]) test(`rolling expiry moves the selected alert below the divider before ${action}`, async ({ page }) => {
  await mockNotificationsApi(page);
  const pages = [];
  await page.route(/\/api\/notifications(?:\?.*)?$/, route => {
    pages.push(new URL(route.request().url()).searchParams);
    return route.fulfill({ json: { notifications: NOTIFICATIONS, next_cursor: null } });
  });
  await page.goto("/");
  const first = page.locator(".notificationCard", { hasText: NOTIFICATIONS[0].title });
  await first.click();
  await page.getByRole("button", { name: "Open selected notification details" }).click();
  const dialog = page.getByRole("dialog", { name: "Notification details" });
  await expect(dialog).toBeVisible();
  const inPeriod = () => pages.filter(params => params.has("created_after") && params.has("created_before"));
  const before = inPeriod().length;
  await page.clock.setFixedTime(now + 59 * 60_000);
  await expect(dialog).toContainText("Outside the selected period", { timeout: 10_000 });
  await expect(page.locator(".railScroll > .notificationCard")).toHaveCount(1);
  await expect(page.locator(".outsideNotifications .notificationCard.isActive")).toContainText(NOTIFICATIONS[0].title);
  await expect(first).toHaveCount(1);
  expect(inPeriod()).toHaveLength(before);
  if (action === "center") {
    await dialog.getByRole("button", { name: "Show 5 min around alert" }).click();
    await expect(dialog).toHaveCount(0);
    const timestamp = Date.parse(NOTIFICATIONS[0].createdAt) / 1000;
    await expect.poll(() => Number(inPeriod().at(-1).get("created_after"))).toBe(timestamp - 150);
    expect(Number(inPeriod().at(-1).get("created_before"))).toBe(timestamp + 150);
    await expect(page.locator(".railScroll > .notificationCard")).toHaveCount(2);
    await expect(page.locator(".notificationCard.isActive, .clearNotificationFocus")).toHaveCount(0);
    await expect(first).toHaveAttribute("data-reference", "true");
    await expect(page.locator(".activityPeriod")).toHaveAccessibleName(/Reference alert/);
  } else {
    await dialog.getByRole("button", { name: "Close", exact: true }).click();
    await expect(page.locator(".outsideNotifications .notificationCard.isActive")).toHaveCount(1);
    await page.locator(".clearNotificationFocus").click();
    await expect(page.getByRole("button", { name: "Open selected notification details" })).toBeDisabled();
  }
});

test("a fixed investigation separates live alerts and reload restores the last rolling period", async ({ page }) => {
  await mockNotificationsApi(page);
  await page.route(/\/api\/notifications(?:\?.*)?$/, route => {
    const end = Number(new URL(route.request().url()).searchParams.get("created_before"));
    const notifications = NOTIFICATIONS.filter(record => Date.parse(record.createdAt) < end * 1000);
    return route.fulfill({ json: { notifications, next_cursor: null } });
  });
  await page.goto("/");
  const period = page.locator(".activityPeriod");
  await expect(period).toContainText("Last hour");
  await period.click();
  await page.getByRole("button", { name: "5 minutes", exact: true }).click();
  await page.locator(".notificationCard", { hasText: NOTIFICATIONS[0].title }).click();
  await period.click();
  await page.getByRole("button", { name: "Yesterday", exact: true }).click();
  await expect(page.locator(".notificationCard")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Clear selection" })).toHaveCount(0);
  await receiveNotification(page, NOTIFICATIONS[0]);
  await receiveNotification(page, NOTIFICATIONS[0]);
  const live = page.getByRole("button", { name: "New alerts outside this period · 1" });
  await expect(live).toBeVisible();
  await expect(page.locator(".notificationCard")).toHaveCount(0);
  await expect(page.getByText("0 in this period · 0 not viewed")).toBeVisible();
  await expect(live).toHaveAttribute("title", /5 minutes/);
  await live.click();
  await expect(period).toContainText("5 minutes");
  await period.click();
  await page.getByRole("button", { name: "Yesterday", exact: true }).click();
  await page.reload();
  await expect(period).toContainText("5 minutes");
  await expect(page.locator(".notificationCard")).toHaveCount(2);
  await expect(page.locator(".notificationCard.isActive")).toHaveCount(0);
});

test("marking the filtered snapshot keeps paged totals and does not read a newer live alert", async ({ page }) => {
  await mockNotificationsApi(page);
  const records = NOTIFICATIONS.map((item, index) => ({ ...item, viewed: false, seq: 40 + index }));
  const arrived = { ...NOTIFICATIONS[1], id: "notif-later", title: "Later live alert" };
  let marked = false;
  let releaseCount;
  const nextCount = new Promise(resolve => { releaseCount = resolve; });
  await page.route(/\/api\/notifications(?:\?.*)?$/, route => route.fulfill({ json: { notifications: records, next_cursor: 40 } }));
  await page.route(/\/api\/notifications\/count\?/, async route => {
    if (marked) await nextCount;
    const total = marked ? 45 : 44;
    return route.fulfill({ json: { total, unread_total: marked ? 1 : 44, through_seq: marked ? 42 : 41, selection_revision: selectionRevision } });
  });
  await page.route("**/api/notifications/viewed/selection?**", async route => {
    expect(new URL(route.request().url()).searchParams.get("through_seq")).toBe("41");
    marked = true;
    await receiveNotification(page, arrived);
    return route.fulfill({ json: { viewed: true } });
  });
  await page.goto("/");
  await expect(page.getByText("44 in this period · 44 not viewed")).toBeVisible();
  await expect(page.getByRole("button", { name: "Load more alerts" })).toBeVisible();
  await page.getByRole("button", { name: "Mark results as viewed" }).click();
  const unread = page.getByRole("img", { name: "Not viewed" });
  await expect(unread).toHaveCount(1);
  await expect(page.locator(".notificationCard", { hasText: arrived.title }).getByRole("img", { name: "Not viewed" })).toBeVisible();
  await expect(page.getByText("44 in this period · 0 not viewed")).toBeVisible();
  releaseCount();
  await expect(page.getByText("45 in this period · 1 not viewed")).toBeVisible();
});

test("explicit pipeline denial hides activity views and preserves the saved choice until a voluntary switch", async ({ page }) => {
  await mockNotificationsApi(page);
  let authorized = false;
  const reads = [];
  await page.addInitScript(() => {
    if (sessionStorage.getItem("seeded")) return;
    localStorage.setItem("toposync.render_mode.v1", "captures");
    sessionStorage.setItem("seeded", "1");
  });
  await page.route("**/api/auth/status", route => route.fulfill({ json: {
    mode: "bypass", authenticated: true, editor_access: { composition: true, pipelines_read: authorized, settings_panels: [] },
  } }));
  await page.route("**/api/pipelines/telemetry/all/captures?**", route => {
    reads.push(authorized);
    return route.fulfill({ json: {
      total: 0, group_count: 0, markers: [], groups: [], bins: [], next_cursor: null, partial: false, earliest_ts: null,
    } });
  });
  await page.goto("/");
  const view = page.getByRole("button", { name: /^View: / });
  const modal = page.getByRole("dialog", { name: "Visualization" });
  await expect(view).toHaveAccessibleName("View: 3D");
  await view.click();
  await expect(modal).toBeVisible();
  await expect(modal.getByRole("heading", { name: "Activity" })).toHaveCount(0);
  await expect(modal.getByText(/^(Metrics|Captures|Timeline)$/)).toHaveCount(0);
  expect(reads).toEqual([]);
  expect(await page.evaluate(() => localStorage.getItem("toposync.render_mode.v1"))).toBe("captures");
  authorized = true;
  await page.reload();
  await expect(view).toHaveAccessibleName("View: Captures");
  await expect.poll(() => reads.length).toBeGreaterThan(0);
  authorized = false;
  await page.reload();
  await view.click();
  await modal.getByText("2D (Plan)", { exact: true }).click();
  await expect(view).toHaveAccessibleName("View: 2D (Plan)");
  expect(await page.evaluate(() => localStorage.getItem("toposync.render_mode.v1"))).toBe("vector2d");
  expect(reads.every(Boolean)).toBe(true);
});

const earlierLive = {
  ...NOTIFICATIONS[0], id: "previous-live", seq: 3, viewed: false, title: "Started before the period",
  createdAt: "2026-06-28T08:00:00.000Z", payload: { priority: "high", realtime: true, status: "open", lifecycle: "update" },
};

test("earlier ongoing alerts stay separate when paging and can center the period on an individual detail", async ({ page }) => {
  await mockNotificationsApi(page);
  const writes = [];
  const queries = [];
  await page.route("**/api/notifications/previous-live", route => route.fulfill({ json: earlierLive }));
  await page.route("**/api/notifications/viewed/selection?**", route => {
    writes.push(Object.fromEntries(new URL(route.request().url()).searchParams));
    return route.fulfill({ json: { viewed: true } });
  });
  await page.route(/\/api\/notifications\?/, route => {
    const params = new URL(route.request().url()).searchParams;
    queries.push(params);
    if (params.has("before")) return route.fulfill({ json: { notifications: [NOTIFICATIONS[0]], next_cursor: null } });
    if (!params.has("include_ongoing")) return route.fulfill({ json: { notifications: [earlierLive], next_cursor: null } });
    return route.fulfill({ json: {
      notifications: [NOTIFICATIONS[1]], next_cursor: 5, ongoing: [earlierLive], ongoing_truncated: false,
    } });
  });
  await page.goto("/");
  const group = page.locator("details.ongoingAlerts");
  await expect(group.locator("summary")).toContainText("Ongoing · 1");
  // This provider has no through_seq. The first page is not the period total.
  await expect(page.getByText("Alerts loaded · 1")).toBeVisible();
  await expect(page.getByRole("button", { name: "Mark results as viewed" })).toHaveCount(0);
  expect(queries[0].get("include_ongoing")).toBe("true");
  await page.getByRole("button", { name: "Load more alerts" }).click();
  await expect(page.locator(".notificationCard")).toHaveCount(2);
  await expect(page.getByText("2 in this period · 0 not viewed")).toBeVisible();
  const nextPage = queries.findLast(query => query.has("before"));
  expect(nextPage.get("before")).toBe("5");
  expect(nextPage.has("include_ongoing")).toBe(false);
  await expect(page.locator(".outsideNotifications .notificationCard")).toHaveCount(0);
  await group.locator("summary").click();
  expect(writes).toEqual([]);
  await group.getByRole("button", { name: /Started before the period/ }).click();
  const dialog = page.getByRole("dialog", { name: "Notification details" });
  await expect(dialog).toContainText("Outside the selected period");
  await expect.poll(() => writes).toEqual([{ notification_id: earlierLive.id }]);
  await dialog.getByRole("button", { name: "Show 5 min around alert" }).click();
  await expect(group).toHaveCount(0);
  await expect(page.locator(".railScroll > .notificationCard")).toContainText([earlierLive.title]);
  await expect(page.locator(".notificationCard.isActive, .clearNotificationFocus")).toHaveCount(0);
  expect(queries.at(-1).has("include_ongoing")).toBe(false);
});

test("the separate live group reacts to closure and rolling expiry without reloading history", async ({ page }) => {
  await mockNotificationsApi(page);
  let reads = 0;
  const recentLive = { ...NOTIFICATIONS[0], payload: earlierLive.payload };
  await page.route(/\/api\/notifications\?/, route => {
    reads++;
    const live = new URL(route.request().url()).searchParams.has("include_ongoing");
    return route.fulfill({ json: {
      notifications: live ? [recentLive] : [], next_cursor: null, ongoing: live ? [earlierLive] : [],
    } });
  });
  await page.goto("/");
  const group = page.locator("details.ongoingAlerts");
  await expect(group.locator("summary")).toContainText("Ongoing · 1");
  const before = reads;
  await page.evaluate(item => {
    const stream = window.__toposyncEventSources.find(source => /\/api\/notifications\/stream$/.test(source.url));
    stream.onmessage(new MessageEvent("message", { data: JSON.stringify({ op: "update", notification: item }) }));
  }, { ...earlierLive, updatedAt: new Date(now).toISOString(), payload: { ...earlierLive.payload, lifecycle: "close" } });
  await expect(group).toHaveCount(0);
  await page.clock.setFixedTime(now + 59 * 60_000);
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect(group.locator("summary")).toContainText("Ongoing · 1");
  await group.locator("summary").click();
  await expect(group.locator(".ongoingAlert")).toContainText(recentLive.title);
  await expect(page.locator(".notificationCard")).toHaveCount(0);
  await expect(page.getByText("0 in this period · 0 not viewed")).toBeVisible();
  expect(reads).toBe(before);
  await page.locator(".activityPeriod").click();
  await page.getByRole("button", { name: "Yesterday", exact: true }).click();
  await expect(group).toHaveCount(0);
});

test("closing a truncated live observation reveals the next one without losing a loaded page", async ({ page }) => {
  await mockNotificationsApi(page);
  const items = Array.from({ length: 21 }, (_, index) => ({
    ...earlierLive, seq: 21 - index, id: "live-" + index, title: "Live record " + index,
  }));
  const requests = [];
  await page.route(/\/api\/notifications\?/, route => {
    const params = new URL(route.request().url()).searchParams;
    requests.push(params);
    if (params.has("before")) return route.fulfill({ json: { notifications: [NOTIFICATIONS[0]], next_cursor: null } });
    return route.fulfill({ json: {
      notifications: [NOTIFICATIONS[1]], next_cursor: 45, ongoing: items.slice(0, 20), ongoing_truncated: items.length > 20,
    } });
  });
  await page.goto("/");
  const group = page.locator("details.ongoingAlerts");
  await expect(group.locator("summary")).toContainText("Ongoing · 20+");
  await page.getByRole("button", { name: "Load more alerts" }).click();
  await expect(page.locator(".notificationCard")).toHaveCount(2);
  const closed = items.shift();
  await page.evaluate(record => {
    const stream = window.__toposyncEventSources.find(source => /\/api\/notifications\/stream$/.test(source.url));
    stream.onmessage(new MessageEvent("message", { data: JSON.stringify({ op: "update", notification: record }) }));
  }, { ...closed, updatedAt: new Date(now).toISOString(), payload: { ...closed.payload, status: "closed" } });
  await expect(group.locator(".ongoingAlert").last()).toContainText("Live record 20");
  await expect(group.locator(".ongoingAlert")).toHaveCount(20);
  await expect(group.locator("summary")).not.toContainText("+");
  await expect(page.locator(".notificationCard")).toHaveCount(2);
  await expect(page.getByRole("button", { name: "Load more alerts" })).toHaveCount(0);
  expect(requests.at(-1).get("limit")).toBe("1");
  expect(requests.at(-1).get("include_ongoing")).toBe("true");
});

test("five minutes survive reload and the earlier section has its own cursor, focus and read scope", async ({ page }) => {
  await mockNotificationsApi(page);
  const rows = [0, 1, 2].map((index) => ({
    ...NOTIFICATIONS[0], id: "scope-" + index, title: "Scope event " + index,
    createdAt: new Date(now - (index === 0 ? 300_000 : 300_000 + index)).toISOString(),
    viewed: false, seq: 10 - index,
  }));
  const writes = [];
  let outsideReads = 0;
  await page.route("**/api/notifications/scope-*", route => route.fulfill({ json: rows.find(item =>
    new URL(route.request().url()).pathname.endsWith(item.id)) }));
  await page.route("**/api/notifications/viewed/selection?**", route => {
    writes.push(Object.fromEntries(new URL(route.request().url()).searchParams));
    return route.fulfill({ json: { viewed: true } });
  });
  await page.route(/\/api\/notifications\/count\?/, route => {
    const total = new URL(route.request().url()).searchParams.get("created_after") === String(now / 1000 - 300) ? 1 : 3;
    return route.fulfill({ json: { total, unread_total: writes.length ? 0 : total, through_seq: 10, selection_revision: selectionRevision } });
  });
  await page.route(/\/api\/notifications\?/, route => {
    const params = new URL(route.request().url()).searchParams;
    const outside = !params.has("created_after") && params.has("created_before");
    const five = params.get("created_after") === String(now / 1000 - 300);
    if (outside) outsideReads++;
    if (outside && params.get("created_before") !== String(now / 1000 - 300)) return route.fulfill({ json: { notifications: [] } });
    if (outside) expect(params.getAll("priority")).toEqual(["high"]);
    const next = params.get("before") === "9";
    return route.fulfill({ json: {
      notifications: outside ? (next ? [rows[1], rows[2]] : [rows[1]]) : five ? [rows[0]] : rows,
      next_cursor: outside && !next ? 9 : null,
    } });
  });
  await page.goto("/");
  await expect(page.locator(".activityPeriod")).toContainText("Last hour");
  await page.locator(".activityPeriod").click();
  await page.getByRole("button", { name: "5 minutes", exact: true }).click();
  await page.reload();
  await expect(page.locator(".activityPeriod")).toContainText("5 minutes");
  const current = page.locator(".railScroll > .notificationCard");
  const older = page.locator(".outsideNotifications .notificationCard");
  await expect(current).toHaveCount(1);
  await expect(current).toContainText(rows[0].title);
  await expect(page.getByRole("heading", { name: "Notifications", level: 2 })).toBeVisible();
  await expect(page.locator(".outsideDivider")).toHaveText("Earlier");
  await expect(older).toHaveCount(1);
  await page.locator(".moreOutside").click();
  await expect(older).toHaveCount(2);
  await expect(older.nth(1)).toContainText(rows[2].title);
  await older.first().click();
  await expect(older.first()).toHaveAttribute("aria-pressed", "true");
  await expect(current).toHaveAttribute("aria-pressed", "false");
  await expect(page.getByText("1 in this period · 1 not viewed")).toBeVisible();
  await page.locator(".clearNotificationFocus").click();
  await expect(page.locator(".notificationCard.isActive")).toHaveCount(0);
  expect(writes).toEqual([]);
  await page.locator(".markAlertResults").click();
  await expect.poll(() => writes.length).toBe(1);
  expect(writes[0]).toMatchObject({ created_after: String(now / 1000 - 300), created_before: String(now / 1000), through_seq: "10" });
  await expect(older.locator(".alertUnread")).toHaveCount(2);
  const reads = outsideReads;
  await page.locator(".activityPeriod").click();
  await page.locator(".activityPeriodModal select").selectOption("all");
  await expect(current).toHaveCount(3);
  await expect(page.locator(".outsideDivider")).toHaveCount(0);
  expect(outsideReads).toBe(reads);
});

test("a closed period shows later and earlier alerts once, without changing its boundaries", async ({ page }) => {
  await mockNotificationsApi(page);
  const reads = [];
  await page.route(/\/api\/notifications\?/, route => {
    const query = new URL(route.request().url()).searchParams;
    const after = Number(query.get("created_after"));
    const before = Number(query.get("created_before"));
    const inside = before && after;
    if (!inside) reads.push([after, before]);
    const index = inside ? 0 : after ? 1 : 2;
    return route.fulfill({ json: { notifications: [{
      ...NOTIFICATIONS[0], id: String(index), title: ["Within", "Later", "Earlier"][index] + " alert",
      createdAt: new Date(after ? after * 1000 : before * 1000 - 1).toISOString(),
    }] } });
  });
  await page.goto("/");
  await page.locator(".activityPeriod").click();
  await page.getByRole("button", { name: "Yesterday", exact: true }).click();
  await expect(page.locator(".outsideDivider")).toHaveText("Other times");
  await expect(page.locator(".railScroll > .notificationCard")).toContainText("Within alert");
  await expect(page.locator(".outsideNotifications .notificationCardTitle")).toHaveText(["Later alert", "Earlier alert"]);
  const [newer, older] = reads.slice(-2);
  expect(newer[0] - older[1]).toBe(86400);
  await expect(page.locator(".activityPeriod")).toContainText("Yesterday");
});

test("short embedded screens allow reading an alert and leaving the panel by keyboard", async ({ page }) => {
  await page.setViewportSize({ width: 667, height: 335 });
  await mockNotificationsApi(page);
  await page.goto("/");
  const bell = page.locator(".notificationsToggleButton");
  await expect(bell).toBeVisible();
  await expect(bell).toHaveAccessibleName("Open notifications");
  await expect(page.locator(".activityPeriod")).toHaveAccessibleName("Period · 1 h");
  const shortcut = page.getByRole("button", { name: "Skip to notifications" });
  await shortcut.focus();
  await page.keyboard.press("Enter");
  await expect(bell).toBeFocused();
  await page.keyboard.press("Enter");
  const close = page.locator(".notificationsCollapseButton");
  await expect(close).toBeFocused();
  const card = page.locator(".notificationCard").first();
  const list = page.locator(".railNotifications .railScroll");
  await expect(card).toBeVisible();
  await card.focus();
  await expect(card).toHaveCSS("outline-style", "solid");
  await expect(card).toBeInViewport({ ratio: 0.99 });
  await page.keyboard.press("Enter");
  await expect(page.locator(".notificationDetailsModalPanel")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(bell).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.locator(".selectedAlert")).toBeVisible();
  await expect.poll(async () => list.evaluate(el => el.clientHeight >= el.querySelector(".notificationCard").offsetHeight)).toBe(true);
  await card.focus();
  await expect(card).toBeInViewport({ ratio: 0.99 });
  await expect(close).toBeInViewport();
  await page.keyboard.press("Escape");
  await expect(bell).toBeFocused();
  await expect(page.locator(".clearNotificationFocus")).toBeVisible();
});

test("the custom period keeps its draft and confirmation above a mobile keyboard", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 723 });
  await mockNotificationsApi(page);
  await page.goto("/");
  await page.locator(".activityPeriod").click();
  const panel = page.locator(".activityPeriodModal");
  await panel.locator("select").selectOption("custom");
  const lastTime = panel.locator('input[type="time"]').last();
  await lastTime.fill("12:30");
  const apply = panel.getByRole("button", { name: "Apply interval" });
  await expect.poll(() => apply.evaluate(button => button.getBoundingClientRect().bottom)).toBeLessThanOrEqual(425);
  await page.setViewportSize({ width: 390, height: 425 });
  await expect(apply).toBeInViewport({ ratio: 0.99 });
  await expect(lastTime).toHaveValue("12:30");
  await apply.click();
  await expect(panel.getByRole("alert")).toBeVisible();
  await expect(lastTime).toHaveValue("12:30");
});
