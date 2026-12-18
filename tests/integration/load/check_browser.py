"""Validate one desktop and one mobile layout. Default to a network-free fixture."""
import json
import sys
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright


def check(store):
    base = Path(__file__).resolve().parent
    targets = json.loads((base / "targets.json").read_text())
    if store != "offline" and store not in targets:
        raise ValueError("Unknown store")
    with sync_playwright() as playwright:
        browser = playwright.firefox.launch(headless=True)
        try:
            for width, height in [(1440, 900), (390, 844)]:
                page = browser.new_page(viewport={"width": width, "height": height}, service_workers="block")
                try:
                    if store == "offline":
                        page.set_content('<button onclick="this.textContent=\'checked\'">check</button>')
                        page.get_by_role("button").click()
                        if page.get_by_role("button").inner_text() != "checked":
                            raise RuntimeError("Firefox click failed")
                    else:
                        host = targets[store]

                        def restrict(route):
                            req = route.request
                            url = urlsplit(req.url)
                            if url.scheme == "https" and url.netloc == host and req.method in ("GET", "HEAD"):
                                route.continue_()
                            else:
                                route.abort()

                        page.route("**/*", restrict)
                        for path in ["/", "/shop/", "/cart/"]:
                            response = page.goto("https://" + host + path, timeout=30000)
                            if response is None or response.status != 200 or not page.locator("body").inner_text().strip():
                                raise RuntimeError("Unexpected response on " + path)
                            if page.evaluate("document.documentElement.scrollWidth > window.innerWidth + 1"):
                                raise RuntimeError("Horizontal overflow on " + path)
                    print("Firefox", browser.version, store, width, "OK")
                finally:
                    page.close()
        finally:
            browser.close()


if __name__ == "__main__":
    check(sys.argv[1] if len(sys.argv) == 2 else "offline")
