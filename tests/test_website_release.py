"""Check the local release pages and their operator instructions without deploying a host."""
import json
import os
from pathlib import Path
import re
import subprocess
import unittest
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / "site"


class ReleasePages(unittest.TestCase):
    def test_local_destinations(self):
        pages = {page.name: page.read_text() for page in SITE.glob("*.html")}
        ids = {name: re.findall(r'\sid="([^"]+)"', html) for name, html in pages.items()}
        for name, html in pages.items():
            self.assertEqual(len(ids[name]), len(set(ids[name])), name)
            for data in re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S):
                json.loads(data)
            for link in re.findall(r'\s(?:href|src)="([^"]+)"', html):
                target = urlsplit(link)
                if target.scheme or target.netloc:
                    continue
                path = target.path.lstrip("/") or name
                with self.subTest(page=name, link=link):
                    self.assertTrue((SITE / path).is_file())
                    if target.fragment:
                        self.assertIn(target.fragment, ids[path])

    def test_operator_guidance(self):
        env = dict(os.environ, _LEANSTACK_LSCTL_DELEGATED="1")
        help_text = [
            subprocess.check_output([ROOT / "core/bin" / command, "--help"], text=True, env=env)
            for command in ("lsctl", "cpctl")
        ]
        self.assertEqual(help_text[0], help_text[1])
        for guide in (ROOT / "README.md", ROOT / "docs/OPERATIONS_MANUAL.md", SITE / "docs.html"):
            with self.subTest(guide=guide.name):
                text = guide.read_text()
                for term in ("Ubuntu 24.04 LTS", "amd64", "site:capacity", "backup:remote", "db:pitr", "db:restore"):
                    self.assertIn(term, help_text[0])
                    self.assertIn(term, text, f"Missing {term} in {guide.name}")
                self.assertNotRegex(text, r'install\.sh [^\n]*--profile=')

    def test_measured_checkout(self):
        evidence = (ROOT / "docs/implementation/evidence/QA-03.md").read_text()
        before, after = re.search(
            r"^\| Measurement \| Baseline `([a-f0-9]+)` \| Candidate `([a-f0-9]+)` \|$", evidence, re.M
        ).groups()
        row = next(line for line in evidence.splitlines() if line.startswith("| Checkout POST p50 / p95 / p99, ms"))
        measurements = [column.strip().split(" / ") for column in row.split("|")[2:4]]
        baseline, candidate = (values[1] for values in measurements)
        change = f"{(float(candidate) / float(baseline) - 1) * 100:.2f}%"
        for page in (ROOT / "README.md", ROOT / "docs/OPERATIONS_MANUAL.md"):
            with self.subTest(page=page.name):
                text = next((line for line in page.read_text().splitlines() if baseline in line), "")
                for term in (before, after, baseline, candidate, change, "1,440", "10%"):
                    self.assertIn(term, text, f"Missing checkout result {term} in {page.name}")
                self.assertLess(text.index(baseline), text.index(candidate))
        checkout = (SITE / "index.html").read_text().split('id="checkout">', 1)[1].split('id="read-latency"', 1)[0]
        self.assertEqual(re.findall(r"<code>(.*?)</code>", checkout), [before, after])
        self.assertEqual(re.findall(r"<td>(.*?)</td>", checkout),
                         [value for pair in zip(*measurements) for value in pair])
        for term in (change, "1,440", "10%"):
            self.assertIn(term, checkout)
        self.assertIn('href="index.html#checkout"', (SITE / "docs.html").read_text())

    def test_copy_examples(self):
        docs = (SITE / "docs.html").read_text()
        examples = re.findall(r'<code>([^<]+)</code>\s*<button [^>]*data-copy="([^"]+)"', docs)
        self.assertTrue(examples)
        self.assertEqual(len(examples), docs.count("data-copy="))
        for shown, copied in examples:
            self.assertEqual(shown, copied)
        for page in ("index.html", "assets/js/main.js"):
            self.assertNotIn("--ssl=letsencrypt", (SITE / page).read_text())

    def test_cloudflare_schedule(self):
        timer = (ROOT / "systemd/cp-cf-sync.timer").read_text()
        schedule = re.search(r"^OnCalendar=(.+)$", timer, re.M).group(1)
        for page in (ROOT / "docs/OPERATIONS_MANUAL.md", SITE / "docs.html",
                     SITE / "index.html", SITE / "assets/js/main.js"):
            with self.subTest(page=page.name):
                after_timer = page.read_text().partition("cp-cf-sync.timer")[2]
                self.assertIn(schedule, after_timer[:40].lower())
