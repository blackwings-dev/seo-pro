import csv
import datetime as dt
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import _paths  # noqa: F401
import seo_intelligence as si
import seo_audit as sa


def record(page,query,clicks=10,impressions=200,position=8):
    return {"page":"https://example.com"+page,"query":query,"clicks":clicks,"impressions":impressions,"position":position}


def page(path,title="Red leather shoes",links=(),**kwargs):
    url="https://example.com"+path
    return {"url":url,"final_url":url,"status":200,"html_parsed":True,"noindex":False,
            "title":title,"canonical":url,"h1":[title],"words":100,"internal_links":list(links),**kwargs}


def audit(*pages):
    return {"start":"https://example.com/","version":"1.7.0","site":{"measurement":{"render":False}},"pages":list(pages)}


def signal(terms,hash_="a"):
    return {"method":"served-lexical-v1","word_count":100,"terms":terms,"sha256":hash_}


class IntelligenceTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)

    def jsonfile(self,name,obj):
        p=self.root/name
        p.write_text(json.dumps(obj),encoding="utf-8")
        return str(p)

    def csvfile(self,name,rows):
        p=self.root/name
        with p.open("w",encoding="utf-8",newline="") as f:
            w=csv.DictWriter(f,fieldnames=si.GSC)
            w.writeheader(); w.writerows(rows)
        return str(p)

    def run_cmd(self,*args,expected=0):
        out,err=io.StringIO(),io.StringIO()
        with redirect_stdout(out),redirect_stderr(err):
            code=si.main(list(args))
        self.assertEqual(code,expected,err.getvalue())
        return out.getvalue(),err.getvalue()

    def test_weighted_aggregation(self):
        a=si.aggregate_gsc([record("/a","one",10,100,2),record("/a","two",20,300,10)],("page",))
        self.assertEqual(a[("https://example.com/a",)]["position"],8)
        self.assertEqual(a[("https://example.com/a",)]["ctr"],.075)

    def test_repeated_page_query_rejected(self):
        r=record("/a","one")
        with self.assertRaises(si.InputError):
            si.aggregate_gsc([r,r],("page","query"))

    def test_jump_links_added_and_app_pages_skipped(self):
        app={**record("/a","one"),"page":"android-app://com.example/x"}
        a=si.aggregate_gsc([record("/a","one",10,100,2),record("/a#price","one",5,50,2),app],("page","query"))
        self.assertEqual(list(a),[("https://example.com/a","one")])
        self.assertEqual(a[("https://example.com/a","one")]["clicks"],15)

    def test_invalid_gsc_rejected(self):
        for r in (record("/a","one",0,200,float("nan")),record("/a","one",210,200,7),record("/a","one",1,200,0)):
            with self.assertRaises(si.InputError):
                si.aggregate_gsc([r],("page","query"))

    def test_opportunities_peer_and_overlap_and_missing(self):
        rows=[record("/a","shoe",2,200),record("/b","shoe",10,200)]+[record("/p"+str(i),"query"+str(i),40,200) for i in range(5)]
        previous=[record("/a","shoe",50,200),record("/lost","missing",20,200)]
        r=si.opportunities(rows,previous)
        self.assertEqual(len(r["quick_wins"]),7)
        self.assertIn("https://example.com/a",[x["page"] for x in r["low_ctr_candidates"]])
        self.assertEqual(r["possible_cannibalization"][0]["query"],"shoe")
        self.assertEqual(r["decline_candidates"][0]["click_loss"],48)
        self.assertEqual(r["not_returned_in_current"][0]["state"],"not_returned")

    def test_opportunities_cli_period_guard(self):
        f=self.csvfile("gsc.csv",[record("/a","shoe")])
        self.run_cmd("opportunities","--gsc",f,"--previous",f,"--segment","ES web","--start","2026-12-01","--end","2026-12-07","--previous-start","2026-11-25","--previous-end","2026-12-01",expected=2)
        out,_=self.run_cmd("opportunities","--gsc",f,"--start","2026-12-01","--end","2026-12-07","--segment","ES web")
        self.assertEqual(json.loads(out)["counts"]["quick_wins"],1)

    def test_graph_avoids_noindex_and_existing_links(self):
        a=page("/a",links=[("https://example.com/b","shoe","nofollow")])
        b=page("/b")
        c=page("/c","Red leather shoes sale")
        d=page("/d"); d["noindex"]=True
        r=si.graph(audit(a,b,c,d))
        self.assertEqual(r["eligible_pages"],3)
        self.assertEqual(r["edges"],[])
        ab=[x for x in r["recommendations"] if x["source"].endswith("/a") and x["destination"].endswith("/b")]
        self.assertEqual(ab,[])
        self.assertTrue(any(x["source"].endswith("/a") and x["destination"].endswith("/c") for x in r["recommendations"]))

    def test_graph_same_language_no_brand_terms_and_three_sources(self):
        pages_=[page(f"/s{i}",f"Acme studio topic{chr(97+i)} waterproof hiking boots",lang="en-GB") for i in range(5)]
        pages_+=[page(f"/n{i}",f"Acme studio note {chr(97+i)*4}",lang="en") for i in range(20)]
        pages_+=[page("/boots","Acme studio waterproof hiking boots",lang="en"),page("/es","Acme studio waterproof hiking boots",lang="es"),
                 page("/blog/page/2","Acme studio waterproof hiking boots",lang="en")]
        r=si.graph(audit(*pages_),limit=1000)["recommendations"]
        boots=[x for x in r if x["destination"].endswith("/boots")]
        self.assertEqual(len(boots),3)
        self.assertTrue(all(set(x["shared_terms"])=={"waterproof","hiking","boots"} for x in boots))
        self.assertFalse([x for x in r if x["source"].endswith("/es") or x["destination"].endswith("/es")])
        self.assertFalse([x for x in r if "/n" in x["destination"] or "/page/2" in x["source"]+x["destination"]])

    def test_graph_redirect_parsed_final_and_exact_url(self):
        a=page("/old")
        a.update(final_url="https://example.com/new/",canonical="https://example.com/new/")
        b=page("/new"); c=page("/new/"); c["html_parsed"]=False
        r=si.graph(audit(a,b,c))
        self.assertEqual({x["url"] for x in r["nodes"]},{"https://example.com/new","https://example.com/new/"})

    def test_private_content_lexical_and_no_data(self):
        a=page("/a",content_signals=signal({"shoe":50,"leather":5}))
        b=page("/b",content_signals=signal({"shoe":50,"leather":5}))
        c=page("/c")
        r=si.content_review(audit(a,b,c))
        self.assertEqual(r["candidate_count"],1)
        self.assertEqual(r["unmeasured_pages"],1)
        self.assertTrue(r["near_duplicate_candidates"][0]["same_normalized_word_fingerprint"])

    def test_parser_excludes_navigation_and_scripts(self):
        p=sa.PageParser()
        p.feed("<head><title>head</title></head><body><nav>ignore nav</nav><main>shoe sale<script>ignore script</script></main><footer>ignore footer</footer></body>")
        self.assertIn("shoe sale",p.content_parts)
        self.assertNotIn("ignore nav",p.content_parts)
        self.assertNotIn("ignore script",p.content_parts)

    def test_intent_gap(self):
        data=audit(page("/a","Red leather shoes"))
        gsc=[record("/a","blue jackets",20,200)]
        gap={"kind":"keyword-gap","rows":[{"keyword":"red leather","search_volume":10,"domain":"rival.com"},{"keyword":"blue jackets","search_volume":200,"domain":"rival.com"}]}
        r=si.intent_review(data,gsc,gap)
        self.assertEqual(len(r["intent_review_candidates"]),1)
        self.assertEqual(r["topic_gap_review_candidates"][0]["state"],"no_lexical_match_in_sample")

    def test_labs_gap_plan_direction_and_dedup(self):
        a=SimpleNamespace(cmd="keyword-gap",domain="own.com",competitor=["rival.com","rival.com"],location_code=2724,language_code="es",limit=10)
        plan=si.labs_plan(a)
        self.assertEqual(len(plan),1)
        self.assertEqual(plan[0][1]["target1"],"rival.com")
        self.assertEqual(plan[0][1]["target2"],"own.com")
        self.assertFalse(plan[0][1]["intersections"])

    def test_paid_dry_run_and_gate_no_auth(self):
        with patch.object(si.kd,"DFS_BASE","https://api.dataforseo.com/v3"),patch.object(si.kd.Meter,"post",side_effect=AssertionError("paid request")):
            _,err=self.run_cmd("keyword-gap","--domain","own.com","--competitor","rival.com","--dry-run")
            self.assertIn("nothing sent",err)
            self.run_cmd("competitors","--domain","own.com",expected=2)
            self.run_cmd("keyword-gap","--domain","own.com","--competitor","rival.com","--competitor","other.com","--max-requests","1","--dry-run",expected=2)

    def test_paid_reject_rogue_base(self):
        with patch.object(si.kd,"DFS_BASE","https://example.org/v3"),patch.object(si.kd.Meter,"post",side_effect=AssertionError("paid request")):
            self.run_cmd("competitors","--domain","own.com","--allow-paid",expected=2)

    def test_paid_partial_result_is_saved_and_out_checked_first(self):
        kws=self.root/"k.txt"; kws.write_text("aaa\nbbb\nccc\n",encoding="utf-8")
        def answer(_self,_endpoint,task,_label):
            if task["keyword"]=="bbb":
                raise si.sd.ApiError("task status 40501")
            return [{"result":[{"items":[{"type":"organic","rank_group":1,"url":"https://own.com/","domain":"own.com"}]}]}]
        args=("rank-check","--keywords-file",str(kws),"--domain","own.com","--allow-paid","--pause","0")
        with patch.object(si.kd,"DFS_BASE","https://api.dataforseo.com/v3"),patch.object(si.kd.Meter,"post",answer):
            out=self.root/"rank.json"
            self.run_cmd(*args,"--out",str(out),expected=2)
            data=json.loads(out.read_text(encoding="utf-8"))
            self.assertTrue(data["partial"])
            self.assertEqual([r["keyword"] for r in data["rows"]],["aaa"])
            self.assertEqual([r["keyword"] for r in data["pending"]],["bbb","ccc"])
        with patch.object(si.kd,"DFS_BASE","https://api.dataforseo.com/v3"),patch.object(si.kd.Meter,"post",side_effect=AssertionError("paid")):
            _,err=self.run_cmd(*args,"--out",str(self.root/"missing"/"r.json"),expected=2)
            self.assertIn("nothing was requested",err)

    def test_graph_link_through_redirect_counts_for_final_page(self):
        old=page("/old"); old.update(final_url="https://example.com/a",canonical="https://example.com/a",html_parsed=False,title="",words=0)
        b=page("/b",links=[("https://example.com/old","x","")])
        r=si.graph(audit(page("/a"),old,b))
        self.assertEqual({n["url"]:n["inlinks"] for n in r["nodes"]}["https://example.com/a"],1)
        self.assertEqual(r["links_via_redirect"],1)
        self.assertFalse([x for x in r["recommendations"] if x["source"].endswith("/b")])

    def test_spreadsheet_guard_undone_in_queries(self):
        self.assertEqual(list(si.aggregate_gsc([record("/a","'@brand")],("query",))),[("@brand",)])

    def test_competitors_skip_own_domain(self):
        tasks=[{"result":[{"items":[{"domain":"www.own.com","intersections":9},{"domain":"rival.com","intersections":3}]}]}]
        self.assertEqual([r["domain"] for r in si.labs_records("competitors",tasks,{"target":"own.com"})],["rival.com"])

    def test_labs_parser_and_meter_cli(self):
        item={"keyword_data":{"keyword":"shoe","keyword_info":{"search_volume":100,"cpc":1},"keyword_properties":{"keyword_difficulty":30}},
              "first_domain_serp_element":{"type":"organic","rank_group":3,"url":"https://rival.com/shoe"}}
        tasks=[{"status_code":20000,"result":[{"items":[item]}]}]
        response={"status_code":20000,"cost":.01,"tasks":tasks}
        with patch.object(si.kd,"DFS_BASE","https://api.dataforseo.com/v3"),patch.dict(os.environ,{"DATAFORSEO_LOGIN":"user","DATAFORSEO_PASSWORD":"secret"}),patch.object(si.sd,"_request",return_value=response) as req:
            out,err=self.run_cmd("keyword-gap","--domain","own.com","--competitor","rival.com","--allow-paid","--max-requests","1")
            row=json.loads(out)["rows"][0]
            self.assertEqual(row["position"],3)
            self.assertEqual(row["search_volume"],100)
            self.assertEqual(req.call_args.kwargs["retries"],1)
            self.assertNotIn("secret",out+err)

    def test_labs_backlink_summary(self):
        response={"status_code":20000,"cost":.01,"tasks":[{"status_code":20000,"result":[{"rank":90,"referring_domains":21,"backlinks":55}]}]}
        with patch.object(si.kd,"DFS_BASE","https://api.dataforseo.com/v3"),patch.dict(os.environ,{"DATAFORSEO_LOGIN":"user","DATAFORSEO_PASSWORD":"secret"}),patch.object(si.sd,"_request",return_value=response):
            out,_=self.run_cmd("backlinks-summary","--domain","own.com","--allow-paid")
            self.assertEqual(json.loads(out)["rows"][0]["referring_domains"],21)

    def test_rank_incomplete_unknown_and_best(self):
        results=[{"position":1,"domain":"own.com","url":"https://own.com/","unresolved":False},
                 {"position":2,"domain":"","url":"https://google.com/goto","unresolved":True},
                 {"position":3,"domain":"rival.com","url":"https://rival.com/","unresolved":False}]
        r=si.rank_observation("shoe",results,["own.com","rival.com","none.com"],3,False)
        self.assertEqual([x["state"] for x in r],["observed","unknown","unknown"])
        clean=[dict(position=i,domain="example.com",url=f"https://example.com/{i}",unresolved=False) for i in range(1,4)]
        self.assertEqual(si.rank_observation("shoe",clean,["own.com"],3,False)[0]["state"],"not_in_observed_depth")

    def test_rank_absent_from_normal_serp_and_www(self):
        serp=[dict(position=i,domain=f"d{i}.com",url=f"https://d{i}.com/",unresolved=False) for i in range(1,9)]
        r=si.rank_observation("shoe",serp,["own.com"],10,False)[0]
        self.assertEqual((r["state"],r["observed_positions"],r["complete_depth"]),("not_in_observed_depth",8,False))
        self.assertEqual(si.rank_observation("shoe",serp[1:],["own.com"],10,False)[0]["state"],"unknown")
        self.assertEqual(si.rank_observation("shoe",[],["own.com"],10,False)[0]["state"],"unknown")
        serp[2]["domain"]="www.own.com"
        self.assertEqual(si.rank_observation("shoe",serp,[si.domain("www.own.com")],10,False)[0]["position"],3)

    def test_rank_cli_device_depth_and_cost_gate(self):
        kws=self.root/"kws.txt"; kws.write_text("test one\ntest two\n",encoding="utf-8")
        with patch.object(si.kd,"DFS_BASE","https://api.dataforseo.com/v3"),patch.object(si.kd.Meter,"post",side_effect=AssertionError("dry")):
            _,err=self.run_cmd("rank-check","--keywords-file",str(kws),"--domain","own.com","--device","mobile","--depth","20","--dry-run","--max-requests","2")
            self.assertIn('"device": "mobile"',err)
            self.assertIn('"depth": 20',err)

    def test_geo_unknown_missing_sources_and_conflict(self):
        def row(q,sources,stamp="2026-12-01 01:00:00 +00:00",available=True):
            return {"question":q,"platform":"google","sources":sources,"sources_available":available,"last_response_at":stamp}
        data=[row("q1",[{"url":"https://own.com/a"}]),row("q2",[],available=False),
              row("q3",[]),row("q3",[{"url":"https://rival.com/a"}])]
        rows,summary=si.geo_panel(data,["q1","q2","q3","q4"],["own.com","rival.com"],"google")
        self.assertEqual([r["state"] for r in rows],["observed","unknown","unknown","unknown"])
        self.assertEqual(summary[0]["citation_rate_observed"],1)
        self.assertIsNone(rows[1]["citations"]["own.com"])
        self.assertEqual(summary[1]["share_of_tracked_domain_citations"],0)

    def test_geo_negative_explicitly_observed_and_host_suffix(self):
        data=[{"question":"q","platform":"google","sources":[{"url":"https://notown.com/a"}],"last_response_at":"2026-12-01T00:00:00Z","sources_available":True}]
        rows,summary=si.geo_panel(data,["q"],["own.com"],"google",True)
        self.assertFalse(rows[0]["citations"]["own.com"])
        self.assertEqual(summary[0]["citation_rate_observed"],0)
        self.assertIsNone(summary[0]["share_of_tracked_domain_citations"])

    def test_geo_freshness_stale_or_future(self):
        def row(q,stamp):
            return {"question":q,"platform":"google","sources":[{"url":"https://own.com/a"}],"last_response_at":stamp,"sources_available":True}
        r,summary=si.geo_panel([row("old","2026-01-01T00:00:00Z"),row("future","2027-01-01T00:00:00Z")],
                           ["old","future"],["own.com"],"google",cutoff=dt.date(2026,10,1),as_of=dt.date(2026,12,24))
        self.assertEqual([x["state"] for x in r],["stale","unknown"])
        self.assertIsNone(summary[0]["citation_rate_observed"])

    def test_actual_http_paid_adapter_against_local_mock_only(self):
        requests=[]
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args): pass
            def do_POST(self):
                task=json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path,task))
                payload={"status_code":20000,"cost":.01,"tasks":[{"status_code":20000,"result":[{"items":[{"domain":"rival.com","intersections":10}]}]}]}
                self.send_response(200); self.send_header("Content-Type","application/json"); self.end_headers()
                self.wfile.write(json.dumps(payload).encode())
        srv=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        threading.Thread(target=srv.serve_forever,daemon=True).start()
        self.addCleanup(srv.server_close); self.addCleanup(srv.shutdown)
        with patch.object(si.kd,"DFS_BASE",f"http://127.0.0.1:{srv.server_address[1]}/v3"),patch.dict(os.environ,{"SEO_PRO_TEST_LOOPBACK":"1","DATAFORSEO_LOGIN":"mock","DATAFORSEO_PASSWORD":"fake"}):
            out,_=self.run_cmd("competitors","--domain","own.com","--allow-paid","--max-requests","1")
        self.assertEqual(requests[0][0],"/v3/dataforseo_labs/google/competitors_domain/live")
        self.assertEqual(requests[0][1][0]["target"],"own.com")
        self.assertEqual(json.loads(out)["rows"][0]["intersections"],10)

    def test_ga4_api_pagination_filter_and_no_missing_data(self):
        response={"dimensionHeaders":[{"name":"landingPage"}],"metricHeaders":[{"name":f} for f in ("sessions","keyEvents","totalRevenue")],
                  "rowCount":2,"metadata":{"currencyCode":"EUR"}}
        def row(path): return {"dimensionValues":[{"value":path}],"metricValues":[{"value":"10"},{"value":"2"},{"value":"15.40"}]}
        calls=[dict(response,rows=[row("/a")]),dict(response,rows=[row("/b")])]
        with patch.dict(os.environ,{"GA4_ACCESS_TOKEN":"secret"}),patch.object(si.sd,"_request",side_effect=calls) as req:
            out,err=self.run_cmd("ga4","--property","123","--start","2026-12-01","--end","2026-12-07","--max-rows","2")
            self.assertEqual(json.loads(out)["rows"][0]["totalRevenue"],15.4)
            self.assertEqual(len(json.loads(out)["rows"]),2)
            self.assertEqual(req.call_args.args[2]["dimensionFilter"]["filter"]["stringFilter"]["value"],"Organic Search")
            self.assertNotIn("secret",out+err)

    def test_business_nulls_and_host_and_query_path_aggregation(self):
        gsc=[record("/a?x=1","one",10,100),record("/a","two",20,200),record("/b","other")]
        ga4=si.envelope("ga4",{"channel":"Organic Search"},[{"landing_page":"/a","sessions":10,"keyEvents":1,"totalRevenue":40},
                                                                      {"landing_page":"/c","sessions":2,"keyEvents":0,"totalRevenue":0}])
        r=si.business(gsc,ga4,"https://example.com")
        by={x["landing_page"]:x for x in r["rows"]}
        self.assertEqual(by["/a"]["search"]["gsc_clicks"],30)
        self.assertEqual(by["/a"]["revenue_per_session"],4)
        self.assertIsNone(by["/b"]["analytics"])
        self.assertIsNone(by["/c"]["search"])

    def test_snapshot_cli_immutable_scoped_regression(self):
        db=str(self.root/"history.sqlite")
        before=audit(page("/"),page("/lost")); changed=page("/"); changed["noindex"]=True
        after=audit(changed,page("/new"))
        bf=self.jsonfile("before.json",before); af=self.jsonfile("after.json",after)
        for name,f in (("before",bf),("after",af)):
            self.run_cmd("snapshot-save","--db",db,"--project","p","--kind","audit","--name",name,"--input",f)
        self.run_cmd("snapshot-save","--db",db,"--project","p","--kind","audit","--name","before","--input",af,expected=2)
        out,_=self.run_cmd("snapshot-compare","--db",db,"--project","p","--before","before","--after","after","--fail-on-regression",expected=1)
        self.assertIn("https://example.com/lost",json.loads(out)["only_before_unobserved_now"])
        self.assertTrue(json.loads(out)["changes"][0]["potential_regression"])
        out,_=self.run_cmd("snapshot-list","--db",db,"--project","another")
        self.assertEqual(json.loads(out),[])

    def test_snapshot_method_and_no_common_guard(self):
        a=audit(page("/"))
        b=audit(page("/other"))
        with self.assertRaises(si.InputError):
            si.audit_diff(a,b)
        b=audit(page("/"))
        b["site"]["measurement"]["render"]=True
        with self.assertRaises(si.InputError):
            si.audit_diff(a,b)

    def test_new_global_robots_block_flags_potential_regression(self):
        before=audit(page("/")); after=audit(page("/"))
        before["site"]["robots"]={"verified_rules":True,"googlebot_scope":"allowed"}
        after["site"]["robots"]={"verified_rules":True,"googlebot_scope":"blocked"}
        r=si.audit_diff(before,after)
        self.assertTrue(r["site_changes"][0]["potential_regression"])
        after["site"]["robots"]["googlebot_scope"]="mostly blocked"
        self.assertTrue(si.audit_diff(before,after)["site_changes"][0]["potential_regression"])
        self.assertFalse(si.audit_diff(after,before)["site_changes"][0]["potential_regression"])

    def test_rank_comparison_no_fabricated_loss(self):
        metadata={"device":"mobile","panel":["q"]}
        a=si.envelope("rank",metadata,[{"keyword":"q","domain":"own.com","state":"observed","position":2}],observed_at="2026-12-01T00:00:00Z")
        b=si.envelope("rank",metadata,[{"keyword":"q","domain":"own.com","state":"not_in_observed_depth","position":None}],observed_at="2026-12-02T00:00:00Z")
        d=si.observation_diff("rank",a,b)["rows"][0]
        self.assertIsNone(d["positions_gained"])
        self.assertEqual(d["comparison"],"depth_boundary_or_absence")
        b["metadata"]={"device":"desktop"}
        with self.assertRaises(si.InputError):
            si.observation_diff("rank",a,b)

    def test_geo_comparison_does_not_count_stale_response(self):
        metadata={"platform":"google"}
        a=si.envelope("geo",metadata,[{"question":"q","state":"observed","last_response_at":"2026-12-01T00:00:00+00:00","citations":{"own.com":True}}])
        b=si.envelope("geo",metadata,[{"question":"q","state":"observed","last_response_at":"2026-12-01T00:00:00+00:00","citations":{"own.com":False}}])
        d=si.observation_diff("geo",a,b)["rows"][0]
        self.assertIsNone(d["changed_citations"])

    def test_output_does_not_overwrite(self):
        f=self.jsonfile("audit.json",audit(page("/")))
        existing=self.root/"out.json"; existing.write_text("keep",encoding="utf-8")
        self.run_cmd("graph","--audit",f,"--out",str(existing),expected=2)
        self.assertEqual(existing.read_text(),"keep")


if __name__=="__main__":
    unittest.main()
