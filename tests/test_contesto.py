"""
Test del raccoglitore di contesto e delle intestazioni per feed, con un server
locale (nessuna rete esterna). I formati riproducono quelli osservati il
02/12/2026: API WordPress di RSM con intestazioni X-WP-Total/X-WP-TotalPages,
RSS MIT con data del canale che cambia a ogni richiesta, pagine HTML Cotral con
token che cambiano a ogni richiesta.
"""
import csv
import gzip
import http.server
import json
import os
import sys
import tarfile
import tempfile
import threading
import unittest
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "collector"))
import contesto_collect as ctx  # noqa: E402
import rsm_collect  # noqa: E402
import verify_archive  # noqa: E402

N_ITEMS = 7          # elementi WordPress finti, 3 per pagina -> 3 pagine


class Fake(http.server.BaseHTTPRequestHandler):
    counter = 0
    status_text = "SERVIZIO REGOLARE"
    seen_headers = []

    def _send(self, body: bytes, ctype: str, extra=None):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        Fake.counter += 1
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path == "/html":
            body = (f"<html><head><script>var nonce='{Fake.counter}';</script></head>"
                    f"<body><main><h2>METROMARE</h2><p>{Fake.status_text}</p></main>"
                    f"<script>t={Fake.counter}</script></body></html>").encode()
            self._send(body, "text/html")
        elif u.path == "/rss":
            body = (f"<rss><channel><pubDate>{Fake.counter}</pubDate>"
                    "<item><title>Sciopero 04/12/2026</title></item></channel></rss>").encode()
            self._send(body, "application/rss+xml")
        elif u.path.startswith("/wp/"):
            per = int(q["per_page"][0])
            page = int(q["page"][0])
            items = [{"id": i, "date": f"2026-01-{i + 1:02d}T00:00:00",
                      "title": {"rendered": f"avviso {i}"}} for i in range(N_ITEMS)]
            chunk = items[(page - 1) * per: page * per]
            pages = (N_ITEMS + per - 1) // per
            self._send(json.dumps(chunk).encode(), "application/json",
                       {"X-WP-Total": str(N_ITEMS), "X-WP-TotalPages": str(pages)})
        elif u.path == "/wpbroken/x":
            self.send_response(500)
            self.end_headers()
        elif u.path == "/pb":
            Fake.seen_headers.append(self.headers.get("X-BusOne-Use"))  # case-insensitive
            # FeedMessage minimo: header (campo 1) con timestamp (campo 3) = 1
            self._send(bytes([0x0A, 0x02, 0x18, 0x01]), "application/octet-stream")
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *a):
        pass


class ContestoTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_normalizzazione_html_ignora_script(self):
        a = b"<html><head><script>x=1</script></head><body><p>SERVIZIO  REGOLARE</p></body></html>"
        b = b"<html><head><script>x=2</script></head><body><p>SERVIZIO REGOLARE</p></body></html>"
        self.assertEqual(ctx.normalize("html", a), ctx.normalize("html", b))
        self.assertEqual(ctx.html_text(a), "SERVIZIO REGOLARE")

    def test_normalizzazione_rss_ignora_data_canale(self):
        a = b"<rss><channel><pubDate>1</pubDate><item>x</item></channel></rss>"
        b = b"<rss><channel><pubDate>2</pubDate><item>x</item></channel></rss>"
        self.assertEqual(ctx.normalize("rss", a), ctx.normalize("rss", b))

    def test_run_salva_solo_cambiamenti_di_contenuto(self):
        sources = {"stato": (self.base + "/html", 0.3, "html", "html"),
                   "scioperi": (self.base + "/rss", 0.3, "rss", "xml"),
                   "rotta": (self.base + "/inesistente", 0.3, "raw", "json")}
        with tempfile.TemporaryDirectory() as d:
            Fake.status_text = "SERVIZIO REGOLARE"
            timer = threading.Timer(0.9, lambda: setattr(Fake, "status_text", "SERVIZIO SOSPESO"))
            timer.start()
            tar, man, rows = ctx.run(d, 2.0, sources, timeout_s=5, tick_s=0.1, log=lambda *_: None)
            timer.cancel()
            by = {}
            for r in rows:
                by.setdefault(r["source"], []).append(r)
            self.assertGreaterEqual(len(by["stato"]), 4)
            # due stati distinti -> esattamente due versioni salvate
            self.assertEqual(sum(int(r["stored"]) for r in by["stato"]), 2)
            # RSS con data del canale variabile -> una sola versione
            self.assertEqual(sum(int(r["stored"]) for r in by["scioperi"]), 1)
            # la fonte in errore e' registrata, non interrompe le altre
            self.assertTrue(all(r["error"] for r in by["rotta"]))
            ok, rep = verify_archive.verify_pair(tar, man)
            self.assertTrue(ok, rep["problems"])
            with tarfile.open(tar) as t:
                names = t.getnames()
            self.assertEqual(len(names), 3)
            self.assertTrue(all(n.startswith(("stato/", "scioperi/")) for n in names))

    def test_harvest_wp_paginazione_completa(self):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "wp.jsonl.gz")
            rep = ctx.harvest_wp(out, base=self.base + "/wp", types=["infomobilita"],
                                 per_page=3, pause_s=0, log=lambda *_: None)
            self.assertEqual(rep["infomobilita"], (N_ITEMS, N_ITEMS))
            with gzip.open(out, "rt") as f:
                items = [json.loads(x) for x in f]
            self.assertEqual(sorted(i["id"] for i in items), list(range(N_ITEMS)))
            self.assertTrue(all(i["_tipo"] == "infomobilita" for i in items))

    def test_harvest_wp_errore_non_silenzioso(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(RuntimeError):
                ctx.harvest_wp(os.path.join(d, "x.gz"), base=self.base + "/wpbroken",
                               types=["x"], pause_s=0, log=lambda *_: None)

    def test_feed_con_intestazioni(self):
        Fake.seen_headers = []
        feeds = {"semplice": self.base + "/pb",
                 "con_intestazioni": (self.base + "/pb", {"X-BusOne-Use": "personal"})}
        with tempfile.TemporaryDirectory() as d:
            tar, man, rows = rsm_collect.run(feeds, d, 0.1, 60, 5, log=lambda *_: None)
            self.assertTrue(all(not r["error"] for r in rows))
            with open(man, newline="") as f:
                urls = {r["feed"]: r["url"] for r in csv.DictReader(f)}
            self.assertEqual(urls["con_intestazioni"], self.base + "/pb")
        got = list(Fake.seen_headers)
        self.assertEqual(sorted(got, key=str), sorted([None, "personal"], key=str))

    def test_configurazione_fonti(self):
        self.assertIn("cotral_vehicle_positions", rsm_collect.ALL_FEEDS)
        url, hdr, _ = rsm_collect.feed_spec(rsm_collect.ALL_FEEDS["cotral_vehicle_positions"])
        self.assertTrue(url.endswith("vehicle-positions.pb"))
        self.assertEqual(hdr["X-BusOne-Use"], "personal")
        # da BusOne solo posizioni (Cotral, ANM); mai i trip update stimati da BusOne
        busone = [rsm_collect.feed_spec(v)[0] for v in rsm_collect.ALL_FEEDS.values()
                  if "busone" in rsm_collect.feed_spec(v)[0]]
        self.assertEqual(len(busone), 2)
        self.assertTrue(all(u.endswith("vehicle-positions.pb") for u in busone))
        # Helsinki: trip update ufficiali HSL ogni 300 s, il resto a ogni ciclo
        self.assertEqual(rsm_collect.feed_spec(rsm_collect.ALL_FEEDS["hsl_trip_updates"])[2], 300)
        self.assertIsNone(rsm_collect.feed_spec(rsm_collect.ALL_FEEDS["hsl_vehicle_positions"])[2])
        u = ctx.meteo_url()
        lat = urllib.parse.parse_qs(urllib.parse.urlparse(u).query)["latitude"][0].split(",")
        self.assertEqual(len(lat), len(ctx.METEO_POINTS))
        for name, spec in ctx.SOURCES.items():
            url, period, kind, ext = spec[:4]
            self.assertIn(kind, ("raw", "html", "rss"))
            self.assertGreaterEqual(period, 300, name)


if __name__ == "__main__":
    unittest.main()
