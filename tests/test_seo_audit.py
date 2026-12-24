import functools
import io
import json
import os
import shutil
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

from _paths import FIXTURES
import seo_audit


class Quiet(SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


def chromium_available() -> bool:
    try:
        import playwright.sync_api  # noqa: F401
    except ImportError:
        return False
    return bool(os.environ.get("SEO_PRO_CHROMIUM")) or os.environ.get("SEO_PRO_TEST_RENDER") == "1"


class AuditTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        handler = functools.partial(Quiet, directory=str(FIXTURES / "site"))
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}/"
        cls.tmp = tempfile.mkdtemp()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        shutil.rmtree(cls.tmp)

    def audit(self, *extra):
        j = os.path.join(self.tmp, "a.json")
        h = os.path.join(self.tmp, "a.html")
        with redirect_stdout(io.StringIO()):
            code = seo_audit.main([self.base, "--crawl", "5", "--delay", "0", "--skip-variants", "--json", j,
                                   "--html", h, "--output", os.path.join(self.tmp, "a.md"), *extra])
        with open(j, encoding="utf-8") as fh:
            data = json.load(fh)
        with open(h, encoding="utf-8") as fh:
            html = fh.read()
        return code, data, html

    def test_crawl_findings_and_reports(self):
        code, data, html = self.audit()
        self.assertEqual(code, 0)
        msgs = [f["message"] for f in data["findings"]]
        self.assertTrue(any("not an absolute URL" in m and "Sitemap" in m for m in msgs))  # relative Sitemap: no crash
        self.assertTrue(any("content may depend on JavaScript" in m for m in msgs))         # spa.html served empty
        self.assertEqual(data["version"], seo_audit.__version__)
        self.assertEqual(len(data["pages"]), 3)
        self.assertIn("<h1>SEO audit</h1>", html)
        self.assertIn("Fix first", html)
        self.assertNotIn("<script src", html)  # self-contained

    def test_content_signals_end_to_end_and_off_by_default(self):
        import seo_intelligence as si
        _, data, _ = self.audit()
        self.assertTrue(all(not p["content_signals"] for p in data["pages"]))
        _, data, _ = self.audit("--content-signals")
        self.assertTrue(any(p["content_signals"].get("method") == "served-lexical-v1" for p in data["pages"]))
        self.assertTrue(data["site"]["measurement"]["content_signals"])
        graph = si.graph(data)
        self.assertEqual(graph["sampled_pages"], len(data["pages"]))
        self.assertGreater(graph["eligible_pages"], 0)

    def test_fail_on_exit_code(self):
        with redirect_stdout(io.StringIO()):
            code = seo_audit.main([self.base, "--skip-variants", "--skip-sitemap", "--fail-on", "warning"])
        self.assertEqual(code, 1)

    def test_missing_input_exits_3(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(seo_audit._main_safe(["--urls", os.path.join(self.tmp, "nope.txt")]), 3)

    @unittest.skipUnless(chromium_available(), "Playwright/Chromium not available (set SEO_PRO_CHROMIUM to run)")
    def test_render_comparison(self):
        _, data, html = self.audit("--render", "--render-wait", "200")
        spa = data["site"]["render"][self.base + "spa.html"]
        self.assertGreater(spa["rendered_words"], 300)
        self.assertEqual(spa["served_words"], 0)
        for k in ("canonical", "title", "h1", "words", "links_only_after_js", "jsonld_only_after_js"):
            self.assertIn(k, spa["differences"])
        self.assertEqual(data["site"]["render"][self.base]["differences"], {})
        self.assertIn("Served HTML vs rendered DOM", html)


    def _serve_dir(self, directory, handler_cls=Quiet):
        handler = functools.partial(handler_cls, directory=directory)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_address[1]}/"

    def _html_findings(self, size_bytes):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        head = "<!doctype html><html lang=\"en\"><head><title>Heavy page for the size check</title></head><body><h1>Heavy</h1><!--"
        tail = "--></body></html>"
        with open(os.path.join(d, "index.html"), "w", encoding="utf-8") as fh:
            fh.write(head + "x" * (size_bytes - len(head) - len(tail)) + tail)
        base = self._serve_dir(d)
        j = os.path.join(self.tmp, "big.json")
        with redirect_stdout(io.StringIO()):
            seo_audit.main([base, "--skip-variants", "--skip-sitemap", "--delay", "0", "--json", j,
                            "--output", os.path.join(self.tmp, "big.md")])
        with open(j, encoding="utf-8") as fh:
            return [f["message"] for f in json.load(fh)["findings"]]

    def test_html_over_2mb_warns_with_googlebot_limit(self):
        msgs = self._html_findings(2_100_000)
        hit = [m for m in msgs if "2 MB" in m]
        self.assertEqual(len(hit), 1)
        self.assertIn("Googlebot", hit[0])
        self.assertIn("not considered for indexing", hit[0])

    def test_html_at_or_under_2mb_does_not_warn(self):
        msgs = self._html_findings(1_900_000)
        self.assertFalse([m for m in msgs if "2 MB" in m or "5 MB" in m])

    def test_no_accept_language_header_is_sent(self):
        seen = []

        class Rec(Quiet):
            def do_GET(self):
                seen.append(self.headers.get("Accept-Language"))
                super().do_GET()

        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        with open(os.path.join(d, "index.html"), "w", encoding="utf-8") as fh:
            fh.write("<!doctype html><html lang=\"en\"><head><title>Language header check page</title></head><body><h1>Hi</h1></body></html>")
        base = self._serve_dir(d, Rec)
        with redirect_stdout(io.StringIO()):
            seo_audit.main([base, "--skip-variants", "--skip-sitemap", "--delay", "0",
                            "--output", os.path.join(self.tmp, "l.md")])
        self.assertTrue(seen)
        self.assertEqual(set(seen), {None})

    def test_nomodule_and_module_scripts_do_not_block(self):
        p = seo_audit.PageParser()
        p.feed('<html><head><script src="/a.js"></script><script src="/poly.js" nomodule></script>'
               '<script type="module" src="/m.js"></script><script src="/d.js" defer></script></head><body></body></html>')
        self.assertEqual(seo_audit.blocking_scripts(p.scripts), ["/a.js"])

    def test_redirect_map_skips_header_in_any_language(self):
        m = os.path.join(self.tmp, "map.csv")
        with open(m, "w", encoding="utf-8") as fh:
            fh.write(f"origen,destino\n{self.base}index.html,{self.base}index.html\n")
        j = os.path.join(self.tmp, "m.json")
        with redirect_stdout(io.StringIO()):
            seo_audit.main(["--redirect-map", m, "--json", j])
        with open(j, encoding="utf-8") as fh:
            rm = json.load(fh)["site"]["redirect_map"]
        self.assertEqual(rm["rows"], 1)
        self.assertEqual(rm["counts"].get("critical", 0), 0)


if __name__ == "__main__":
    unittest.main()
