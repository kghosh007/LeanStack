// Run from the checkout root with Playwright and Chromium. Only loopback is used.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const { randomBytes } = require("node:crypto");
const { chromium } = require("playwright");

const operator = randomBytes(32).toString("hex");
const build = "b".repeat(40);
const assets = { "/": "text/html", "/fleet.js": "text/javascript", "/sw.js": "text/javascript",
  "/fleet.css": "text/css", "/app.webmanifest": "application/manifest+json",
  "/icon-192.png": "image/png", "/icon-512.png": "image/png" };
let saved, submits = 0, withdrawn = false, stale = false, badReceipt = false, revoked = false;
const server = http.createServer(async (req, res) => {
  if (Object.hasOwn(assets, req.url)) {
    res.setHeader("Content-Type", assets[req.url]);
    return res.end(fs.readFileSync("core/pwa" + (req.url === "/" ? "/index.html" : req.url)));
  }
  assert.equal(req.method, "POST");
  assert.equal(req.headers.authorization === "Bearer " + operator, true);
  assert.equal(req.headers.cookie, undefined);
  let raw = "";
  for await (const chunk of req) raw += chunk;
  const data = JSON.parse(raw);
  const send = (status, fields) => {
    res.writeHead(status, { "Content-Type": "application/json", "Cache-Control": "no-store" });
    res.end(JSON.stringify({ api: 1, ...fields }));
  };
  if (revoked) return send(401, { error: "unauthorized" });
  if (withdrawn && data.host === "east") return send(403, { error: "denied" });
  if (req.url === "/v1/capabilities") {
    const scopes = [data.host === "east" ? { site: 1, action: "site:pool" } : { site: 2, action: "watcher:status" }];
    return send(200, { host: data.host, scopes, version: build, contact: Math.floor(Date.now()/1000), stale });
  }
  if (req.url === "/v1/submit") {
    submits++;
    if (saved) assert.equal(data.operation, saved.operation);
    assert.match(data.operation, /^[a-f0-9]{32}$/);
    assert.deepEqual(data, { operation: data.operation, host: "east", version: build, site: 1, action: "site:pool", workers: 3 });
    saved = { ...data, state: "pending", observed: null, stale: false, updated: 12345, retry: "poll" };
    return res.destroy(); // The controller accepted the operation but the response was lost.
  }
  assert.equal(req.url, "/v1/status");
  if (data.host !== saved.host || data.operation !== saved.operation) return send(403, { error: "denied" });
  send(200, badReceipt ? { ...saved, site: 2, observed: 77 } : saved);
});

(async () => {
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  const browser = await chromium.launch({ executablePath: process.env.CHROME });
  try {
    const context = await browser.newContext({ viewport: { width: 1280, height: 850 } });
    const page = await context.newPage();
    page.setDefaultTimeout(6500);
    const errors = [];
    let sends = 0;
    page.on("request", r => { if (r.url().endsWith("/v1/submit")) sends++; });
    page.on("pageerror", e => errors.push(e.message));
    const wait = text => page.getByText(text, { exact: true }).first().waitFor();
    const login = async () => {
      await page.fill("#names", "east, west");
      await page.setInputFiles("#key", { name: "operator.key", mimeType: "text/plain", buffer: Buffer.from(operator) });
      await page.click("#login button");
      await wait("Recent contact");
      assert.equal(await page.locator("#welcome").isVisible(), false);
    };
    const screenshot = async name => {
      if (process.env.SHOTS) await page.screenshot({ path: process.env.SHOTS + "/" + name + ".png", fullPage: true });
    };
    const origin = "http://127.0.0.1:" + server.address().port;
    await page.route(origin + "/seed", route => route.fulfill({
      contentType: "text/html", body: '<link rel="icon" href="data:,">',
    }));
    await page.goto(origin + "/seed");
    await page.evaluate(async () => {
      await caches.open("leanstack-fleet-1");
      await caches.open("unrelated");
    });
    await page.goto(origin);
    await page.evaluate(() => navigator.serviceWorker.ready.then(() => true));
    await page.waitForFunction(() => navigator.serviceWorker.controller !== null);
    assert.deepEqual(await page.evaluate(async () => (await caches.keys()).sort()),
      ["leanstack-fleet-2", "unrelated"]);
    await page.evaluate(() => caches.delete("unrelated"));
    await screenshot("login");
    await login();
    const cards = page.locator("article");
    assert.equal(await cards.count(), 2);
    const east = cards.first();
    const west = cards.last();
    assert.equal(await west.locator("option").count(), 2);
    await west.locator("select").selectOption("2/watcher:status");
    assert.equal(await west.locator("input").isVisible(), false);
    await east.locator("select").selectOption("1/site:pool");
    await east.locator("input").fill("3");
    await east.locator("button").click();
    await page.getByText("Cancel").click();
    assert.equal(submits, 0);
    await east.locator("button").click();
    await page.getByText("Submit request").click();
    await wait("Unconfirmed");
    await page.locator("#notice").waitFor();
    await page.click("#refresh");
    await wait("pending");
    await context.setOffline(true);
    await page.getByText(/Disconnected/).waitFor();
    assert.equal(await west.locator("button").isDisabled(), true);
    await screenshot("pending");
    saved.state = "succeeded";
    saved.observed = 3;
    badReceipt = true;
    await context.setOffline(false);
    await page.locator("#notice").waitFor();
    assert.equal(await page.locator("#receipts").innerText().then(s => s.includes("77 ·")), false);
    badReceipt = false;
    await page.click("#refresh");
    await wait("succeeded");
    assert.equal(sends, 1);
    console.log("One browser submission, %d wire attempts, one operation ID", submits);
    await page.setViewportSize({ width: 360, height: 800 });
    await screenshot("mobile");
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    await context.setOffline(true);
    await page.reload();
    await wait("Manage your fleet");
    assert.equal(await page.locator("#login button").isDisabled(), true);
    assert.equal(await page.locator("#receipts section").count(), 0);
    assert.deepEqual(await page.evaluate(async () => {
      const cache = await caches.open((await caches.keys())[0]);
      return [(await cache.keys()).map(r => new URL(r.url).pathname).sort(), localStorage.length, sessionStorage.length];
    }), [Object.keys(assets).filter(s => s !== "/sw.js").sort(), 0, 0]);
    await context.setOffline(false);
    await login();
    await page.fill("#operation", saved.operation);
    await page.click("#lookup button");
    await wait("succeeded");
    stale = true;
    await page.click("#refresh");
    await wait("Stale");
    await east.locator("select").selectOption("1/site:pool");
    assert.equal(await east.locator("button").isDisabled(), true);
    withdrawn = true;
    await page.click("#refresh");
    await wait("No access");
    await wait("Unavailable");
    assert.equal(await east.locator("option").count(), 0);
    assert.doesNotMatch(await page.locator("#receipts").innerText(), /Observed/);
    revoked = true;
    await page.click("#refresh");
    await page.getByText(/Key expired/).waitFor();
    assert.equal(await cards.count(), 0);
    await page.click("#lock");
    await wait("Manage your fleet");
    assert.deepEqual(errors, []);
    console.log("PASS Chromium", browser.version(), "scope, cancellation, lost response, offline, invalid receipt, reconnect, audit, stale, withdrawal, revocation");
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; }).finally(() => server.close());
