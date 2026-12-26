"""Verify the private density pilot's traffic and cache boundaries."""
from collections import Counter
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

LOAD = Path(__file__).resolve().parent / "integration/load"
with patch.object(sys, "path", [str(LOAD), *sys.path]):
    import density


class Density(unittest.TestCase):
    def test_fixed_loopback_clients(self):
        hosts = [density.SHOP] + [f"blog{i:02}.example.test" for i in range(1, 51)]
        self.assertEqual({density.client_address(h, False) for h in hosts}, {"127.0.0.1"})
        self.assertEqual([density.client_address(h, True) for h in hosts], [f"127.0.0.{i}" for i in range(1, 52)])
        with self.assertRaises(ValueError):
            density.client_address("blog51.example.test", True)

    def test_warmup_must_release_workers_and_drain_listeners(self):
        with patch.object(Path, "read_text", side_effect=["3", "1", "1"]), \
                patch.object(density, "observe", side_effect=[(2, 1), (0, 1)]), \
                patch.object(density.time, "sleep") as sleep:
            density.drain_warmup()
            self.assertEqual(sleep.call_count, 2)
        with patch.object(Path, "read_text", return_value="2"), patch.object(density.time, "sleep"):
            with self.assertRaisesRegex(ValueError, "did not drain"):
                density.drain_warmup()

    def test_only_busy_placement_reads_retry(self):
        busy = subprocess.CompletedProcess([], 75)
        ready = subprocess.CompletedProcess([], 0, b'{"reserved_workers":2}')
        with patch.object(density.time, "sleep"), patch.object(subprocess, "run", side_effect=[busy, ready]):
            self.assertEqual(density.read_placement(density.SHOP)["reserved_workers"], 2)
        for code, attempts in ((75, 6), (1, 1)):
            result = subprocess.CompletedProcess([], code)
            with patch.object(density.time, "sleep"), patch.object(subprocess, "run", return_value=result) as run:
                with self.assertRaises(subprocess.CalledProcessError):
                    density.read_placement(density.SHOP)
                self.assertEqual(run.call_count, attempts)

    def test_fixed_shop_rate_and_fair_readers(self):
        readers = [f"blog{i:02}.example.test" for i in range(1, 6)]
        for mode, visits in (("idle", 0), ("fixed", 30), ("scaled", 75), ("burst", 25)):
            jobs = density.schedule(readers, mode, 30)
            self.assertEqual([t for t, h in jobs if h == density.SHOP], list(range(0, 30, 6)))
            counts = Counter(h for t, h in jobs if h != density.SHOP)
            self.assertEqual([counts[h] for h in readers], [visits // 5] * 5)
            if mode == "burst":
                for t in range(0, 30, 6):
                    self.assertEqual({h for start, h in jobs if start == t}, {*readers, density.SHOP})
        with self.assertRaises(ValueError):
            density.schedule(readers, "fixed", 4)

    def test_fast_arrivals_cannot_hide_queue_samples(self):
        readers = [f"blog{i:02}.example.test" for i in range(1, 6)]

        def fake_visit(host, profile, product, ca, due, samples, separate):
            self.assertFalse(separate)
            samples.append((host, "post" if host == density.SHOP else "home", 20, 30, 0))
            return 1 if host == density.SHOP else None

        with patch.object(density.time, "sleep"), patch.object(density, "visit", fake_visit), \
                patch.object(density, "observe", return_value=(0, 4 * 1024**2)) as observe, \
                patch.object(density, "cpu", side_effect=[[0] * 8, [1, 0, 0, 9, 0, 0, 0, 0]]), \
                patch.object(density, "wp", return_value="[]"), patch.object(density, "reconcile"), \
                patch("builtins.print"):
            density.measure([{"product": 12}] + [{}] * 5, readers, "scaled", 6, "A", None, (), {})
            self.assertEqual(observe.call_count, 13)

    def test_private_post_and_reads(self):
        post = {"cache-control": "private, no-store"}
        check = density.check_response
        check("B", "post", post, b"", density.SHOP)
        check("C", "cart", {"x-microcache": "BYPASS", "cache-control": "no-store"}, b"", density.SHOP)
        for extra in ({"x-microcache": "HIT"}, {"age": "1"}, {"x-cache": "HIT"},
                      {"cache-control": "private"}, {"cache-control": "public, private, no-store"},
                      {"cache-control": "private, no-store, s-maxage=30"}):
            with self.assertRaises(ValueError):
                check("B", "post", post | extra, b"", density.SHOP)
        with self.assertRaises(ValueError):
            check("A", "cart", post, b"", density.SHOP)

    def test_warm_page_must_belong_only_to_the_right_site(self):
        for profile, expected in (("A", "BYPASS"), ("B", "HIT"), ("C", "HIT")):
            headers = {"x-microcache": expected}
            density.check_response(profile, "home", headers, b"DENSITY-shop", density.SHOP)
            for body in (b"", b"DENSITY-blog01", b"DENSITY-shop DENSITY-blog01"):
                with self.assertRaises(ValueError):
                    density.check_response(profile, "home", headers, body, density.SHOP)
            with self.assertRaises(ValueError):
                density.check_response(profile, "home", headers | {"set-cookie": "session"}, b"DENSITY-shop",
                                       density.SHOP)
