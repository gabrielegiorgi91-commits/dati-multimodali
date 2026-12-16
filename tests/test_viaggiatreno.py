"""
Test del raccoglitore ViaggiaTreno e della cifratura, con un server locale che
riproduce i formati verificati il 01/12/2026 (nessuna rete esterna).
"""
import csv
import http.server
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
import urllib.parse
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "collector"))
import viaggiatreno_collect as vt  # noqa: E402

DAY_MS = 1796079600000      # mezzanotte del 01/12/2026 a Roma, come nei dati reali


def board(code):
    return [{"codOrigine": "S08411", "numeroTreno": 20607, "dataPartenzaTreno": DAY_MS,
             "categoriaDescrizione": " REG", "codiceCliente": 2},
            {"codOrigine": "S01700", "numeroTreno": 9511, "dataPartenzaTreno": DAY_MS,
             "categoriaDescrizione": " FR", "codiceCliente": 1}]


class FakeVT(http.server.BaseHTTPRequestHandler):
    seen_dates = []

    def do_GET(self):
        path = urllib.parse.unquote(self.path)
        parts = path.strip("/").split("/")
        if parts[0] == "autocompletaStazione":
            body = ("CIAMPINO|S08702\nCIAMPINO AEROPORTO|S99999\n" if parts[1] == "CIAMPINO"
                    else "").encode()
        elif parts[0] in ("partenze", "arrivi"):
            FakeVT.seen_dates.append(parts[2])
            body = json.dumps(board(parts[1])).encode()
        elif parts[0] == "andamentoTreno":
            orig, num, day = parts[1], parts[2], parts[3]
            if int(day) != DAY_MS:
                self.send_response(204)
                self.end_headers()
                return
            body = json.dumps({"numeroTreno": int(num), "provvedimento": 0,
                               "fermate": [{"id": orig, "programmata": 1, "ritardo": 2},
                                           {"id": "S08409", "programmata": 2, "ritardo": 3}]}).encode()
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class TestViaggiaTreno(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = http.server.HTTPServer(("127.0.0.1", 0), FakeVT)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}/"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def test_js_date_format(self):
        dt = datetime(2026, 12, 1, 10, 18, 46, tzinfo=vt.ROME)
        self.assertEqual(vt.js_date(dt), "Tue Dec 01 2026 10:18:46 GMT+0100")

    def test_rome_midnight_matches_real_data(self):
        self.assertEqual(vt.rome_midnight_ms(datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)), DAY_MS)

    def test_boards_then_trains(self):
        with tempfile.TemporaryDirectory() as d:
            tar, man, treni, n = vt.run_boards(d, timeout=5, pause_s=0, base=self.base)
            self.assertEqual(n, 2)                          # duplicati tra stazioni rimossi
            rows = list(csv.DictReader(open(man)))
            boards = [r for r in rows if r["kind"] in ("partenze", "arrivi")]
            # 18 stazioni verificate + CIAMPINO risolta = 19 stazioni x 2 tabelloni
            self.assertEqual(len(boards), 38)
            res = {r["key"]: r for r in rows if r["kind"] == "risoluzione"}
            self.assertEqual(res["CIAMPINO"]["n_items"], "S08702")   # corrispondenza esatta
            self.assertEqual(res["MAGLIANA"]["error"], "nome non trovato")
            with tarfile.open(tar) as t:
                self.assertEqual(len([m for m in t.getnames() if m.startswith(("partenze", "arrivi"))]), 38)
            self.assertTrue(all(s.endswith("GMT+0100") for s in FakeVT.seen_dates))
            tar2, man2, nreq, ok = vt.run_trains([treni], d, timeout=5, day_ms=DAY_MS,
                                                 pause_s=0, base=self.base)
            self.assertEqual((nreq, ok), (2, 2))
            r2 = list(csv.DictReader(open(man2)))
            self.assertTrue(all(r["n_items"] == "2" for r in r2))
            # un giorno diverso non produce richieste
            _, _, nreq0, _ = vt.run_trains([treni], d, timeout=5, day_ms=DAY_MS + 86400000,
                                           pause_s=0, base=self.base)
            self.assertEqual(nreq0, 0)
            # senza --day-ms: prima della mezzanotte di Roma (22:50 UTC = 23:50) prende i treni del giorno
            _, man3, nreq3, ok3 = vt.run_trains([treni], d, timeout=5, pause_s=0, base=self.base,
                                                now=datetime(2026, 12, 1, 22, 50, tzinfo=timezone.utc))
            self.assertEqual((nreq3, ok3), (2, 2))
            self.assertTrue(all(r["url"].endswith(f"/{DAY_MS}") for r in csv.DictReader(open(man3))))
            # dopo la mezzanotte di Roma ViaggiaTreno non li serve piu': non si chiedono
            _, _, nreq4, _ = vt.run_trains([treni], d, timeout=5, pause_s=0, base=self.base,
                                           now=datetime(2026, 12, 1, 23, 30, tzinfo=timezone.utc))
            self.assertEqual(nreq4, 0)
            # scadenza gia' passata: nessuna richiesta, i treni restano nel manifest come non scaricati
            _, man5, nreq5b, ok5b = vt.run_trains([treni], d, timeout=5, day_ms=DAY_MS, pause_s=0,
                                                  base=self.base,
                                                  deadline=datetime(2000, 1, 1, tzinfo=timezone.utc))
            self.assertEqual((nreq5b, ok5b), (2, 0))
            self.assertTrue(all(r["error"] == "oltre la scadenza" for r in csv.DictReader(open(man5))))
            # due giorni dopo i treni non sono piu' richiesti
            _, _, nreq5, _ = vt.run_trains([treni], d, timeout=5, pause_s=0, base=self.base,
                                           now=datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc))
            self.assertEqual(nreq5, 0)

    def test_circulation_days_only_today_in_rome(self):
        # 23:30 UTC del 1/12 e' gia' il 2/12 a Roma
        self.assertEqual(vt.circulation_days(datetime(2026, 12, 1, 23, 30, tzinfo=timezone.utc)),
                         {DAY_MS + 86400000})
        self.assertEqual(vt.circulation_days(datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)),
                         {DAY_MS})


class TestTrainsWindow(unittest.TestCase):
    """La finestra serale dei treni deve cadere prima della mezzanotte di Roma."""

    def setUp(self):
        import continuo
        self.c = continuo

    def test_window_in_rome_time_winter_and_summer(self):
        inv = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(self.c.rome_today_at(inv, self.c.TRAINS_START),
                         datetime(2026, 12, 16, 21, 45, tzinfo=timezone.utc))
        self.assertEqual(self.c.rome_today_at(inv, self.c.TRAINS_DEADLINE),
                         datetime(2026, 12, 16, 22, 58, tzinfo=timezone.utc))
        est = datetime(2027, 7, 1, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(self.c.rome_today_at(est, self.c.TRAINS_START),
                         datetime(2027, 7, 1, 20, 45, tzinfo=timezone.utc))

    def test_block_is_cut_at_window_start(self):
        now = datetime(2026, 12, 16, 21, 15, tzinfo=timezone.utc)    # 22:15 di Roma
        self.assertEqual(self.c.cut_for_trains(now, 55 * 60), 30 * 60)
        now = datetime(2026, 12, 16, 19, 0, tzinfo=timezone.utc)     # blocco che non tocca la finestra
        self.assertEqual(self.c.cut_for_trains(now, 55 * 60), 55 * 60)
        now = datetime(2026, 12, 16, 21, 50, tzinfo=timezone.utc)    # gia' dentro la finestra
        self.assertEqual(self.c.cut_for_trains(now, 55 * 60), 55 * 60)


@unittest.skipUnless(shutil.which("openssl"), "openssl non disponibile")
class TestEncryption(unittest.TestCase):
    def test_roundtrip_same_command_as_workflow(self):
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "x.tar.gz")
            data = os.urandom(200_000)
            open(src, "wb").write(data)
            env = dict(os.environ, ARCHIVE_KEY="chiave-di-prova-123")
            subprocess.run(["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "200000",
                            "-salt", "-pass", "env:ARCHIVE_KEY", "-in", src, "-out", src + ".enc"],
                           check=True, env=env)
            enc = open(src + ".enc", "rb").read()
            self.assertNotEqual(enc[16:1000], data[:984])
            subprocess.run(["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "200000",
                            "-pass", "env:ARCHIVE_KEY", "-in", src + ".enc", "-out", src + ".dec"],
                           check=True, env=env)
            self.assertEqual(open(src + ".dec", "rb").read(), data)
            bad = subprocess.run(["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "200000",
                                  "-pass", "pass:sbagliata", "-in", src + ".enc", "-out", src + ".bad"],
                                 capture_output=True)
            self.assertNotEqual(bad.returncode, 0)


if __name__ == "__main__":
    unittest.main()
