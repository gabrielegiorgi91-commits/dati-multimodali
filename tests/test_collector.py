"""
Test del raccoglitore. Eseguire dalla radice del repository:
    python -m unittest discover -s tests -v
Non richiedono rete esterna: i feed sono simulati da un server HTTP locale.
"""
import csv
import hashlib
import http.server
import os
import sys
import tarfile
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "collector"))

import rsm_collect as rc        # noqa: E402
import verify_archive as va     # noqa: E402


# --- costruzione di messaggi GTFS-Realtime sintetici (formato wire) ---------
def varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def ld(field_no: int, payload: bytes) -> bytes:
    return varint((field_no << 3) | 2) + varint(len(payload)) + payload


def vi(field_no: int, value: int) -> bytes:
    return varint((field_no << 3) | 0) + varint(value)


def feed_message(ts: int, n_entities: int) -> bytes:
    header = ld(1, b"2.0") + vi(3, ts)
    body = ld(1, header)
    for i in range(n_entities):
        body += ld(2, ld(1, f"e{i}".encode()))
    return body


class TestProtobufParsing(unittest.TestCase):
    def test_varint_roundtrip(self):
        for n in [0, 1, 127, 128, 300, 1_764_500_000, 2**40]:
            v, pos = rc.read_varint(varint(n), 0)
            self.assertEqual(v, n)

    def test_summary(self):
        msg = feed_message(1_764_500_000, 7)
        self.assertEqual(rc.summarize_feed(msg), (1_764_500_000, 7))

    def test_empty_feed(self):
        self.assertEqual(rc.summarize_feed(feed_message(42, 0)), (42, 0))

    def test_truncated_is_not_fatal(self):
        msg = feed_message(1_764_500_000, 3)[:-2]
        self.assertEqual(rc.summarize_feed(msg), (None, None))


# --- server locale che simula RSM ------------------------------------------
class FakeRSM(http.server.BaseHTTPRequestHandler):
    calls = {"alerts": 0, "trips": 0}

    def do_GET(self):
        if self.path == "/alerts.pb":
            # contenuto costante: deve essere salvato una sola volta
            FakeRSM.calls["alerts"] += 1
            body = feed_message(1000, 2)
        elif self.path == "/trips.pb":
            # contenuto che cambia a ogni richiesta: sempre salvato
            FakeRSM.calls["trips"] += 1
            body = feed_message(2000 + FakeRSM.calls["trips"], 5)
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class TestEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = http.server.HTTPServer(("127.0.0.1", 0), FakeRSM)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def test_collection_dedup_errors_and_verification(self):
        base = f"http://127.0.0.1:{self.port}"
        feeds = {"alerts": f"{base}/alerts.pb", "trips": f"{base}/trips.pb",
                 "missing": f"{base}/missing.pb"}
        with tempfile.TemporaryDirectory() as d:
            tar_path, csv_path, rows = rc.run(feeds, d, duration_s=2.5,
                                              interval_s=1.0, timeout_s=5,
                                              log=lambda *_: None)
            by = lambda f: [r for r in rows if r["feed"] == f]
            n_cycles = len(by("alerts"))
            self.assertGreaterEqual(n_cycles, 3)
            # costante -> 1 solo snapshot salvato; variabile -> tutti salvati
            self.assertEqual(sum(int(r["stored"]) for r in by("alerts")), 1)
            self.assertEqual(sum(int(r["stored"]) for r in by("trips")), n_cycles)
            # errore HTTP registrato, non fatale, nulla salvato
            self.assertTrue(all(r["http_status"] == 404 and r["error"]
                                for r in by("missing")))
            self.assertEqual(sum(int(r["stored"]) for r in by("missing")), 0)
            # campi estratti dal protobuf
            self.assertTrue(all(r["entity_count"] == 2 for r in by("alerts")))
            self.assertTrue(all(r["feed_header_ts"] == 1000 for r in by("alerts")))
            # archivio coerente col manifest
            with tarfile.open(tar_path) as t:
                names = t.getnames()
                for r in rows:
                    if r["stored"]:
                        data = t.extractfile(r["member"]).read()
                        self.assertEqual(hashlib.sha256(data).hexdigest(), r["sha256"])
            self.assertEqual(len(names), 1 + n_cycles)
            ok, rep = va.verify_pair(tar_path, csv_path)
            self.assertTrue(ok, rep["problems"])
            with open(csv_path, newline="") as f:
                self.assertEqual(len(list(csv.DictReader(f))), len(rows))

    def test_feed_with_own_period_is_fetched_less_often(self):
        base = f"http://127.0.0.1:{self.port}"
        feeds = {"alerts": f"{base}/alerts.pb", "trips": (f"{base}/trips.pb", {}, 2.0)}
        with tempfile.TemporaryDirectory() as d:
            _, _, rows = rc.run(feeds, d, duration_s=4.5, interval_s=1.0, timeout_s=5,
                                log=lambda *_: None)
            n_a = sum(1 for r in rows if r["feed"] == "alerts")
            n_t = sum(1 for r in rows if r["feed"] == "trips")
            self.assertGreaterEqual(n_a, 5)
            self.assertEqual(n_t, (n_a + 1) // 2)    # cicli 1, 3, 5: uno ogni due

    def test_verifier_detects_tampering(self):
        base = f"http://127.0.0.1:{self.port}"
        with tempfile.TemporaryDirectory() as d:
            tar_path, csv_path, _ = rc.run({"trips": f"{base}/trips.pb"}, d,
                                           duration_s=0.5, interval_s=1.0,
                                           timeout_s=5, log=lambda *_: None)
            with open(csv_path, newline="") as f:
                rows = list(csv.DictReader(f))
            rows[0]["sha256"] = "0" * 64
            with open(csv_path, "w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=rc.MANIFEST_FIELDS)
                w.writeheader()
                w.writerows(rows)
            ok, rep = va.verify_pair(tar_path, csv_path)
            self.assertFalse(ok)
            self.assertTrue(any("impronta" in p for p in rep["problems"]))


if __name__ == "__main__":
    unittest.main()
