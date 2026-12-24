"""Regression tests for the audit hardening. Local fixtures/mocks only, no live APIs."""
import csv
import gzip
import io
import ipaddress
import json
import os
import tempfile
import threading
import unittest
from contextlib import redirect_stdout, redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

import _paths  # noqa: F401
import seo_audit as sa
import search_data as sd
import keyword_data as kd
import crawl_logs as cl


class ScopeTests(unittest.TestCase):
    def test_public_allowlist_and_www_variants(self):
        scope = sa.NetworkScope()
        scope.authorize("https://example.com/")
        with patch.object(sa, "resolved_addresses", return_value={ipaddress.ip_address("93.184.216.34")}):
            self.assertEqual(scope.check("http://www.example.com/a"), ("http", "www.example.com", 80))
            for url in ("file:///etc/hosts", "http://127.0.0.1/", "http://other.example/a",
                        "https://example.com:444/", "https://user@example.com/", "https://example.com:0/"):
                with self.subTest(url=url), self.assertRaises(sa.ScopeError):
                    scope.check(url)
            scope.authorize("https://other.example/", variants=False)
            self.assertEqual(scope.check("https://other.example/a")[1], "other.example")

    def test_dns_private_mixed_and_mapped_addresses_block(self):
        scope = sa.NetworkScope()
        scope.authorize("https://example.com/")
        for address in ("127.0.0.1", "10.1.2.3", "169.254.169.254", "::ffff:127.0.0.1", "224.1.1.1", "fc00::1"):
            with self.subTest(address=address), patch.object(sa, "resolved_addresses", return_value={
                ipaddress.ip_address("93.184.216.34"), ipaddress.ip_address(address)
            }), self.assertRaises(sa.ScopeError):
                scope.check("https://example.com/")

    def test_explicit_local_origin_does_not_authorise_other_ports(self):
        scope = sa.NetworkScope()
        scope.authorize("http://127.0.0.1:8123/")
        self.assertEqual(scope.check("http://127.0.0.1:8123/path")[2], 8123)
        with self.assertRaises(sa.ScopeError):
            scope.check("http://127.0.0.1:8124/path")

    def server(self, handler):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_address[1]}"

    def test_redirect_to_unapproved_origin_never_contacts_destination(self):
        hits = []
        class Sink(BaseHTTPRequestHandler):
            def log_message(self, *_): pass
            def do_GET(self):
                hits.append(self.path)
                self.send_response(200); self.end_headers()
        destination = self.server(Sink)
        class Redirect(BaseHTTPRequestHandler):
            def log_message(self, *_): pass
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", destination + "/not-authorised")
                self.end_headers()
        source = self.server(Redirect)
        r, chain = sa.fetch_follow(source + "/", sa.UA_DEFAULT, 2)
        self.assertTrue(r.error.startswith("scope:"))
        self.assertEqual(hits, [])
        self.assertEqual(chain[0][1], 302)

    def test_renderer_route_blocks_non_read_and_unapproved_destination(self):
        renderer = object.__new__(sa.Renderer)
        renderer.scope = sa.NetworkScope()
        renderer.scope.authorize("http://127.0.0.1:8123/")
        renderer.blocked = 0
        from unittest.mock import Mock
        for method, url, allowed in [
            ("GET", "http://127.0.0.1:8123/app", True),
            ("POST", "http://127.0.0.1:8123/app", False),
            ("GET", "http://127.0.0.1:8124/app", False),
        ]:
            route = Mock()
            route.request.method, route.request.url = method, url
            renderer._route(route)
            self.assertEqual(route.continue_.called, allowed)
            self.assertEqual(route.abort.called, not allowed)
        self.assertEqual(renderer.blocked, 2)

    def test_api_redirect_does_not_forward_authorisation(self):
        hits = []
        class Sink(BaseHTTPRequestHandler):
            def log_message(self, *_): pass
            def do_GET(self):
                hits.append(self.headers.get("Authorization"))
                self.send_response(200); self.end_headers()
        destination = self.server(Sink)
        class Redirect(BaseHTTPRequestHandler):
            def log_message(self, *_): pass
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", destination)
                self.end_headers()
        source = self.server(Redirect)
        with self.assertRaisesRegex(sd.ApiError, "HTTP 302"):
            sd._request(source, headers={"Authorization": "Bearer synthetic-test"}, retries=1)
        self.assertEqual(hits, [])

    def test_gzip_bounded_and_concatenated_members(self):
        raw = gzip.compress(b"x" * 500_000)
        decoded, cut = sa._gunzip(raw, 4096)
        self.assertEqual(len(decoded), 4096)
        self.assertTrue(cut)
        decoded, cut = sa._gunzip(gzip.compress(b"hello") + gzip.compress(b"world"), 50)
        self.assertEqual(decoded, b"helloworld")
        self.assertFalse(cut)

    def test_proxy_resolves_names_the_local_machine_cannot(self):
        scope = sa.NetworkScope()
        scope.authorize("https://example.com/")
        with patch.object(sa, "resolved_addresses", side_effect=sa.ScopeError("could not validate destination DNS")), \
             redirect_stderr(io.StringIO()):
            with patch.object(sa, "uses_proxy", return_value=False), self.assertRaises(sa.ScopeError):
                scope.check("https://example.com/")
            with patch.object(sa, "uses_proxy", return_value=True):
                self.assertEqual(scope.check("https://example.com/")[1], "example.com")
                with self.assertRaises(sa.ScopeError):
                    scope.check("https://other.example/")
        # A private address that does resolve stays blocked, proxy or not.
        with patch.object(sa, "resolved_addresses", return_value={ipaddress.ip_address("10.0.0.1")}), \
             patch.object(sa, "uses_proxy", return_value=True), self.assertRaises(sa.ScopeError):
            scope.check("https://example.com/")

    def test_fetch_through_proxy_without_local_dns(self):
        class Proxy(BaseHTTPRequestHandler):
            def log_message(self, *_): pass
            def do_GET(self):
                self.send_response(200); self.end_headers(); self.wfile.write(b"via proxy")
        proxy = self.server(Proxy)
        opener = sa.urllib.request.build_opener(sa._NoRedirect(), sa.urllib.request.ProxyHandler({"http": proxy}))
        with patch.object(sa, "_OPENER_PROXY", opener), redirect_stderr(io.StringIO()), \
             patch.object(sa.urllib.request, "getproxies", return_value={"http": proxy}), \
             patch.object(sa.urllib.request, "proxy_bypass", return_value=False):
            r = sa.fetch("http://only-via-proxy.invalid/", sa.UA_DEFAULT, 5)
        self.assertEqual((r.status, r.body, r.error), (200, b"via proxy", None))

    def test_private_network_only_when_asked_and_never_metadata(self):
        for address in ("192.168.1.50", "10.0.0.5", "100.100.1.2"):
            url = f"http://{address}:3000/"
            scope = sa.NetworkScope()
            scope.authorize(url)
            with self.subTest(address=address), self.assertRaises(sa.ScopeError):
                scope.check(url)
            scope.authorize(url, private=True)
            self.assertEqual(scope.check(url)[2], 3000)
            with self.assertRaises(sa.ScopeError):
                scope.check(f"http://{address}:3001/")
        for address in ("169.254.169.254", "224.1.1.1", "0.0.0.0"):
            scope = sa.NetworkScope()
            scope.authorize(f"http://{address}/", private=True)
            with self.subTest(address=address), self.assertRaises(sa.ScopeError):
                scope.check(f"http://{address}/")

    def test_scope_and_redirect_chain_fail_closed(self):
        scope = sa.NetworkScope()
        scope.authorize("https://example.com/")
        r = sa.Response("https://example.com/a", 302, {"location": "/a"}, b"", 0)
        with patch.object(sa, "fetch", return_value=r) as fetch:
            result, _ = sa.fetch_follow(r.url, sa.UA_DEFAULT, 1, scope=scope)
        self.assertEqual(result.error, "redirect loop")
        self.assertEqual(fetch.call_count, 1)


class AccuracyTests(unittest.TestCase):
    def test_agent_specific_robots_header_and_multiple_meta(self):
        p = sa.PageParser()
        p.feed('<meta name="robots" content="index"><meta name="bingbot" content="noindex">'
               '<meta name="robots" content="max-image-preview: none">')
        self.assertNotIn("noindex", sa.robots_directives(p, "bingbot: noindex", ("googlebot",)))
        self.assertNotIn("none", sa.robots_directives(p, "bingbot: noindex", ("googlebot",)))
        self.assertIn("noindex", sa.robots_directives(p, "bingbot: noindex", ("bingbot",)))
        self.assertIn("noindex", sa.robots_directives(p, "bingbot: noindex\nnoindex", ("googlebot",)))
        p.feed('<meta name="robots" content="noindex">')
        self.assertIn("noindex", sa.robots_directives(p, "", ("googlebot",)))

    def test_robots_partial_explicit_path_longest_and_tie(self):
        rules = [("disallow", "/"), ("allow", "/public/"), ("disallow", "/public/admin")]
        self.assertEqual(sa.robots_scope(rules), "mostly blocked")
        self.assertTrue(sa.robots_path_allowed(rules, "/public/a"))
        self.assertFalse(sa.robots_path_allowed(rules, "/public/admin"))
        self.assertTrue(sa.robots_path_allowed([("allow", "/x"), ("disallow", "/x")], "/x"))
        self.assertTrue(sa.robots_path_allowed([("disallow", "/*.pdf$")], "/a.pdf?x=1"))
        self.assertFalse(sa.robots_path_allowed([("disallow", "/*.pdf$")], "/x/a.pdf"))
        self.assertEqual(sa.robots_scope([("disallow", "/")]), "blocked")

    def robots_findings(self, robots, path="/"):
        audit = sa.Audit(sa.UA_DEFAULT, 1)
        r = sa.Response("https://example.com/robots.txt", 200, {}, robots.encode(), 0)
        with patch.object(sa, "fetch", return_value=r):
            audit.check_robots("https://example.com" + path)
        return audit

    def test_site_wide_block_with_exception_stays_critical_for_every_engine(self):
        audit = self.robots_findings("User-agent: *\nDisallow: /\nAllow: /ads.txt\n")
        critical = [f.message for f in audit.findings if f.severity == "critical"]
        self.assertEqual(len(critical), 2)
        self.assertTrue(any("Googlebot" in m for m in critical) and any("Bingbot" in m for m in critical))
        self.assertTrue(any("AI search agents blocked" in f.message for f in audit.findings))
        self.assertEqual(audit.site["robots"]["bots"]["Googlebot"], "mostly blocked")
        # The audited path is one of the exceptions: worth a warning, not a blocker.
        audit = self.robots_findings("User-agent: *\nDisallow: /\nAllow: /blog/\n", "/blog/post")
        self.assertFalse([f for f in audit.findings if f.severity == "critical"])
        self.assertTrue(any("Googlebot" in f.message and f.severity == "warning" for f in audit.findings))

    def test_normal_exclusions_are_reported_as_allowed(self):
        audit = self.robots_findings("User-agent: *\nDisallow: /api/\nDisallow: /*?sort=\n")
        self.assertEqual(set(audit.site["robots"]["bots"].values()), {"allowed"})
        self.assertFalse([f for f in audit.findings if "Googlebot" in f.message or "Bingbot" in f.message])
        audit = self.robots_findings("User-agent: bingbot\nDisallow: /shop/\n", "/shop/a")
        self.assertTrue(any("audited path for Bingbot" in f.message for f in audit.findings))

    def test_trailing_slash_resources_not_collapsed(self):
        self.assertNotEqual(sa.norm("https://example.com/a"), sa.norm("https://example.com/a/"))
        self.assertEqual(sa.norm("https://EXAMPLE.COM/a#frag"), "https://example.com/a")

    def test_self_closing_svg_does_not_hide_following_text(self):
        p = sa.PageParser()
        p.feed("<body><svg/><p>SEO content</p></body>")
        self.assertEqual(p.word_count, 2)

    def test_markdown_and_html_literal_evidence(self):
        audit = sa.Audit(sa.UA_DEFAULT, 1)
        audit.add("warning", "56", "<script>bad</script> | [link](https://bad.invalid)", "https://example.com")
        md, html = sa.render_markdown(audit, "https://example.com"), sa.render_html(audit, "https://example.com")
        self.assertIn("&lt;script&gt;bad", md)
        self.assertNotIn("<script>bad", html)
        self.assertIn(r"\[link\]", md)

    def test_migration_merge_counts_after_once(self):
        with tempfile.TemporaryDirectory() as directory:
            def write(name, data):
                p = os.path.join(directory, name)
                with open(p, "w", encoding="utf-8") as f: f.write(data)
                return p
            before = write("before.csv", "page,clicks,impressions,position\n/a,10,100,2\n/b,20,200,4\n")
            after = write("after.csv", "page,clicks,impressions,position\n/new,35,350,3\n")
            mapping = write("map.csv", "old_url,new_url\n/a,/new\n/b,/new\n")
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                code = sd.main(["compare", "--before", before, "--after", after, "--map", mapping])
            rows = list(csv.DictReader(io.StringIO(out.getvalue())))
            self.assertEqual(code, 0)
            self.assertEqual(len(rows), 1)
            self.assertEqual((rows[0]["clicks_before"], rows[0]["clicks_after"], rows[0]["clicks_delta"]), ("30", "35", "5"))

    def test_csv_formulas_are_text_and_numbers_stay_numbers(self):
        self.assertEqual(sd._safe_cell(" =1+1"), "' =1+1")
        self.assertEqual(sd._safe_cell("+query"), "'+query")
        self.assertEqual(sd._safe_cell(-23), -23)
        self.assertEqual(sd._safe_cell("normal"), "normal")


class BudgetAndPrivacyTests(unittest.TestCase):
    def test_paid_request_not_retried_and_budget_counts_attempt(self):
        meter = kd.Meter(SimpleNamespace(max_requests=1, stop_after_cost=None))
        with patch.object(kd, "_auth", return_value={"Authorization": "synthetic"}), \
             patch.object(kd._sd, "_request", side_effect=sd.ApiError("timeout")) as request:
            with self.assertRaisesRegex(sd.ApiError, "may have been billed"):
                meter.post("/anything", {}, "test")
            self.assertEqual(request.call_count, 1)
            self.assertEqual(request.call_args.kwargs["retries"], 1)
            with self.assertRaisesRegex(sd.ApiError, "budget"):
                meter.post("/anything", {}, "test-again")
            self.assertEqual(request.call_count, 1)

    def test_paid_cost_threshold_stops_before_next_request(self):
        meter = kd.Meter(SimpleNamespace(max_requests=10, stop_after_cost=0.01))
        result = {"cost": 0.02, "status_code": 20000, "tasks": [{"status_code": 20000}]}
        with patch.object(kd, "_auth", return_value={}), patch.object(kd._sd, "_request", return_value=result) as request:
            meter.post("/anything", {}, "test")
            with self.assertRaisesRegex(sd.ApiError, "threshold"):
                meter.post("/anything", {}, "test-again")
            self.assertEqual(request.call_count, 1)

    def test_dry_run_budget_refuses_plan_before_network(self):
        out = io.StringIO()
        with redirect_stderr(out), patch.object(kd._sd, "_request") as req:
            code = kd.main(["serp", "--keywords", "uno,dos", "--max-requests", "1", "--dry-run"])
        self.assertEqual(code, 2)
        req.assert_not_called()

    def test_log_query_values_and_impostor_ips_redacted(self):
        self.assertEqual(cl.display_path("/product?token=synthetic-secret&page=2"), "/product?token=REDACTED&page=REDACTED")
        self.assertEqual(cl.display_path("/a?x=1", True), "/a?x=1")
        a = cl.Analysis()
        a.impostor_ips[("203.0.113.9", "Googlebot")] = 2
        v = cl.Verifier("none", None, "/tmp", 0, 1)
        self.assertNotIn("203.0.113.9", json.dumps(cl.to_json(a, v)))
        self.assertIn("203.0.113.9", json.dumps(cl.to_json(a, v, True)))

    def test_dns_failure_not_misclassified(self):
        v = cl.Verifier("dns", None, "/tmp", 5, 1)
        with patch.object(cl.socket, "gethostbyaddr", side_effect=OSError("temporary DNS failure")):
            self.assertIsNone(v._dns("203.0.113.1", [".googlebot.com"]))


if __name__ == "__main__":
    unittest.main()
