// Run from the checkout root with PHP, Playwright and Chromium. Use only disposable loopback data.
const assert = require("node:assert/strict");
const { randomBytes } = require("node:crypto");
const { spawn } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { once } = require("node:events");
const { chromium } = require("playwright");

async function exercise(browser, jsonOnly) {
  const site = fs.mkdtempSync(path.join(os.tmpdir(), "analytics-"));
  const key = randomBytes(20).toString("hex");
  for (const file of ["api", "assets", "analytics.html", "index.html"]) {
    fs.cpSync("site/" + file, path.join(site, file), { recursive: true });
  }
  fs.mkdirSync(path.join(site, "data"));
  const server = spawn("php", [...(jsonOnly ? ["-n"] : []), "-S", "127.0.0.1:0", "-t", site], {
    env: { ...process.env, LEANSTACK_TELEMETRY_SECRET: key },
  });
  const context = await browser.newContext({ viewport: { width: 1280, height: 800 } });
  try {
    const [startup] = await once(server.stderr, "data");
    const origin = startup.toString().match(/http:\/\/127\.0\.0\.1:\d+/)[0];
    const page = await context.newPage();
    page.setDefaultTimeout(5500);
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    const requests = [];
    let malformed = false;
    let lostDelete = false;
    await page.route("**/*", route => {
      const req = route.request();
      if (new URL(req.url()).origin !== origin) return route.abort();
      if (req.url().includes("/api/")) {
        if (req.url().includes(key) || req.url().includes("auth=")) errors.push("Credential in URL");
        if (req.method() !== "POST") requests.push(req.method());
        if (req.method() === "GET" && malformed) return route.fulfill({ json: { ok: true, events: [null] } });
        if (req.method() === "DELETE" && lostDelete) return route.abort();
      }
      return route.continue();
    });
    await page.goto(origin);
    await page.click("#cache-sim-surgical-btn");
    await page.click("#cache-sim-reset-btn");
    assert.equal(await page.locator(".cache-page-card:not(.warm)").count(), 0);
    await page.click("#isolation-test-purge-btn");
    assert.match(await page.innerText("#isolation-beta-status"), /HIT/);
    const recorded = page.waitForResponse(r => r.url().includes("/api/") &&
      r.request().postData()?.includes("fixture-copy") && r.ok());
    await page.evaluate(() => LeanStackAnalytics.track("fixture-copy", { value: "<img src=x>" }, "conversion"));
    await recorded;
    await page.goto(origin + "/analytics.html");
    const login = async pass => {
      await page.fill("#access-passcode", pass);
      await page.click("#btn-unlock");
    };
    await login("rejected");
    await page.waitForSelector("#auth-error-msg");
    assert.deepEqual(requests, ["GET"]);
    malformed = true;
    await login(key);
    await page.waitForSelector("#btn-unlock:enabled");
    assert.ok(await page.isHidden("#dashboard-view"));
    malformed = false;
    await login(key);
    await page.waitForSelector("#dashboard-view");
    const data = await page.evaluate(() => LeanStackAnalytics.fetchServerData(sessionStorage.ls_active_pass));
    assert.equal(data.source, jsonOnly ? "json_fallback" : "sqlite");
    assert.ok(data.events.some(e => e.name === "fixture-copy"));
    await page.selectOption("#event-filter", "conversion");
    await page.locator("#event-table-body").getByText("fixture-copy").waitFor();
    assert.equal(await page.locator("#event-table-body img").count(), 0);
    await page.setViewportSize({ width: 390, height: 844 });
    await page.locator("#mobile-event-cards").getByText("fixture-copy").waitFor();
    assert.equal(await page.locator("#mobile-event-cards img").count(), 0);
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    await page.fill("#new-passcode", "test-local");
    await page.click("#btn-update-pass");
    await page.waitForSelector("#pass-update-status:not(.hidden)");
    assert.ok(await page.evaluate(pass => sessionStorage.ls_active_pass === pass, key));
    lostDelete = true;
    assert.equal(await page.evaluate(async () => {
      try {
        await LeanStackAnalytics.clearServerData(sessionStorage.ls_active_pass);
        return false;
      } catch {
        return true;
      }
    }), true);
    assert.equal(requests.filter(x => x === "DELETE").length, 1);
    lostDelete = false;
    await page.evaluate(() => {
      localStorage.ls_telemetry_history = "{";
      LeanStackAnalytics.track("local-copy", {}, "conversion");
    });
    await context.setOffline(true);
    await page.click("#btn-refresh");
    await page.locator("#mobile-event-cards").getByText("local-copy").waitFor();
    assert.equal(await page.innerText("#data-source-badge"), "Local Session Buffer");
    await context.setOffline(false);
    await page.click("#btn-refresh");
    await page.locator("#mobile-event-cards").getByText("fixture-copy").waitFor();
    await page.check("#auto-refresh-toggle");
    await page.click("#btn-logout");
    assert.equal(await page.isChecked("#auto-refresh-toggle"), false);
    assert.doesNotMatch(await page.textContent("#dashboard-view"), /fixture-copy/);
    await context.setOffline(true);
    await login("test-local");
    await page.locator("#mobile-event-cards").getByText("local-copy").waitFor();
    assert.ok(await page.evaluate(() => !sessionStorage.ls_active_pass));
    await page.click("#btn-logout");
    await context.setOffline(false);
    await login(key);
    await page.waitForSelector("#dashboard-view");
    page.once("dialog", dialog => dialog.accept());
    await page.click("#btn-clear-logs");
    await page.locator("#mobile-event-cards").getByText(/No events/).waitFor();
    assert.equal(requests.filter(x => x === "DELETE").length, 2);
    await page.goto(origin + "/analytics.html");
    await page.waitForSelector("#dashboard-view");
    await page.setContent("<main></main>");
    for (const file of ["analytics", "main"]) await page.addScriptTag({ path: "site/assets/js/" + file + ".js" });
    const html = fs.readFileSync("site/analytics.html", "utf8");
    await page.addScriptTag({ content: html.match(/<script>([\s\S]*?)<\/script>/)[1] });
    await page.evaluate(() => {
      document.dispatchEvent(new Event("DOMContentLoaded"));
      document.dispatchEvent(new MouseEvent("click"));
      localStorage.ls_telemetry_history = '[null,{"name":7}]';
    });
    assert.deepEqual(await page.evaluate(() => LeanStackAnalytics.getLogs()), []);
    assert.deepEqual(errors, []);
    console.log("PASS", data.source, "desktop, mobile, bearer, offline, logout, deletion, absent DOM");
  } finally {
    await context.close();
    server.kill();
    await once(server, "close");
    fs.rmSync(site, { recursive: true, force: true });
  }
}

(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROME });
  try {
    for (const jsonOnly of [false, true]) await exercise(browser, jsonOnly);
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
