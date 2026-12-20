"""Validate one desktop and one mobile layout. Default to a network-free fixture."""
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright


def observe(page, label, width, step):
    # Keep unsupported browser entries null. Scripted actions do not establish field INP.
    page.wait_for_timeout(500)
    sample = page.evaluate("""() => {
        const nav = performance.getEntriesByType("navigation")[0];
        return {ttfb_ms: nav?.responseStart || null, load_ms: nav?.loadEventEnd || null,
                lcp_ms: window.lastPaint || null, cls: window.maxShift ?? null,
                resources: performance.getEntriesByType("resource").length};
    }""")
    if page.evaluate("PerformanceObserver.supportedEntryTypes.includes('layout-shift')") and sample["cls"] is None:
        raise RuntimeError("Layout observer did not start")
    print(json.dumps(dict(site=label, viewport=width, step=step, **sample)), flush=True)


def edge_assets(page, host):
    # Use browser-discovered same-origin URLs. Requests through the API context skip the local HTTP cache.
    assets = page.evaluate("""() => performance.getEntriesByType('resource').map(r => r.name)""")
    seen = set()
    for url in assets:
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.netloc != host or parts.query or parts.fragment:
            continue
        extension = parts.path.rsplit(".", 1)[-1].lower()
        if extension in seen or extension not in ("css", "js", "jpg", "png", "webp", "woff2"):
            continue
        response = page.request.get(url, max_redirects=0, timeout=15000)
        if response.status != 200 or response.headers.get("cf-cache-status") != "HIT" or "set-cookie" in response.headers:
            raise RuntimeError("Missing warm Cloudflare asset evidence")
        seen.add(extension)
    if not seen:
        raise RuntimeError("No public assets measured")
    return sorted(seen)


def check(store):
    base = Path(__file__).resolve().parent
    targets = {} if store == "offline" else json.loads((base / "targets.json").read_text())
    tenant = next((s for s in targets.get("sites", []) if s["id"] == store), None)
    if store != "offline" and not tenant and store not in ("origin", "uncached", "cloudflare", "gcore"):
        raise ValueError("Unknown store")
    if tenant and (os.environ.get("RUN_APPROVED") != "yes" or
                   not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", store)):
        raise ValueError("Unapproved browser fixture")
    with sync_playwright() as playwright:
        engine = os.environ.get("BROWSER_ENGINE", "firefox")
        if engine not in ("chromium", "firefox"):
            raise ValueError("Unknown browser")
        browser = getattr(playwright, engine).launch(headless=True, executable_path=os.environ.get("BROWSER_BIN"))
        try:
            for width, height in [(1440, 900), (390, 844)]:
                page = browser.new_page(viewport={"width": width, "height": height}, service_workers="block")
                try:
                    page.add_init_script("""(() => {
                        const types = PerformanceObserver.supportedEntryTypes;
                        if (types.includes('largest-contentful-paint')) {
                            new PerformanceObserver(list => {
                                window.lastPaint = list.getEntries().at(-1).startTime;
                            }).observe({type:'largest-contentful-paint', buffered:true});
                        }
                        if (types.includes('layout-shift')) {
                            let first = 0, last = 0, sum = 0;
                            window.maxShift = 0;
                            new PerformanceObserver(list => {
                                for (const e of list.getEntries()) {
                                    if (e.hadRecentInput) continue;
                                    if (!sum || e.startTime - last >= 1000 || e.startTime - first >= 5000) {
                                        first = e.startTime;
                                        sum = 0;
                                    }
                                    last = e.startTime;
                                    sum += e.value;
                                    window.maxShift = Math.max(window.maxShift, sum);
                                }
                            }).observe({type:'layout-shift', buffered:true});
                        }
                    })()""")
                    if store == "offline":
                        page.goto('data:text/html,<h1>Benchmark</h1><button onclick="this.textContent=\'checked\'">check</button>')
                        observe(page, store, width, 0)
                        page.get_by_role("button").click()
                        if page.get_by_role("button").inner_text() != "checked":
                            raise RuntimeError("Browser click failed")
                    else:
                        host = tenant["host"] if tenant else targets[store]
                        if not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", host):
                            raise ValueError("Invalid browser host")

                        def restrict(route):
                            req = route.request
                            url = urlsplit(req.url)
                            if url.scheme == "https" and url.netloc == host and req.method in ("GET", "HEAD"):
                                route.continue_()
                            else:
                                route.abort()

                        page.route("**/*", restrict)
                        paths = ["/", *tenant["paths"]] if tenant else ["/", "/shop/"]
                        if not tenant or tenant.get("product"):
                            paths.append("/cart/")
                        for step, path in enumerate(paths):
                            if not re.fullmatch(r"/(?:[a-z0-9_-]+/)*", path):
                                raise ValueError("Invalid browser path")
                            response = page.goto("https://" + host + path, timeout=30000)
                            if response is None or response.status != 200 or not page.locator("body").inner_text().strip():
                                raise RuntimeError("Unexpected response on " + path)
                            if tenant and tenant["marker"] not in page.content():
                                raise RuntimeError("Unexpected tenant")
                            if tenant and targets["configuration"] == "D":
                                status = response.headers.get("cf-cache-status", "")
                                expected = ("BYPASS", "DYNAMIC") if path == "/cart/" else ("HIT", "MISS", "EXPIRED", "REVALIDATED")
                                if status not in expected:
                                    raise RuntimeError("Unexpected Cloudflare response")
                                if step == 0:
                                    print(json.dumps(dict(site=store, viewport=width, edge_hits=edge_assets(page, host))))
                            observe(page, store, width, step)
                            if page.evaluate("document.documentElement.scrollWidth > window.innerWidth + 1"):
                                raise RuntimeError("Horizontal overflow on " + path)
                    print(engine, browser.version, store, width, "OK", file=sys.stderr)
                finally:
                    page.close()
        finally:
            browser.close()


if __name__ == "__main__":
    check(sys.argv[1] if len(sys.argv) == 2 else "offline")
