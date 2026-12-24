"""SEO intelligence: reproducible, bounded analyses of real exports, with optional read-only APIs.
All conclusions are observations or review candidates, never ranking guarantees.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import heapq
import json
import math
import os
import re
import sqlite3
import sys
import time
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import keyword_data as kd
import search_data as sd

__version__ = "1.0.0"
MAX_BYTES = 100_000_000
MAX_ROWS = 500_000
MAX_PAGES = 2_000
MAX_PANEL = 500
LABS = "/dataforseo_labs/google/"
STOP = set("the and for with from this that are was have has your you our can will not all more about what how when into other los las una unos unas del para por con que como sus son más este esta estos estas sobre entre desde puede todo todos nuestro nuestra tus muy sin donde quien its who why which their they them than then also any some been were would should could only just very qué cómo cuándo cuál quién porque hay ser está están fue han hasta cada otro otra otros otras".split())


class InputError(ValueError):
    pass


def read_json(path):
    if Path(path).stat().st_size > MAX_BYTES:
        raise InputError("JSON file exceeds 100 MB cap")
    with open(path, encoding="utf-8-sig") as f:
        return json.load(f, parse_constant=lambda _: (_ for _ in ()).throw(InputError("Non-finite JSON number")))


def read_csv(path, required=()):
    if Path(path).stat().st_size > MAX_BYTES:
        raise InputError("CSV file exceeds 100 MB cap")
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        fields = reader.fieldnames or []
        if not set(required) <= set(fields) or len(fields) != len(set(fields)):
            raise InputError("CSV columns missing or repeated: required " + ", ".join(required))
        rows = []
        for r in reader:
            if len(rows) >= MAX_ROWS:
                raise InputError("CSV exceeds row cap; use a representative cohort")
            if None in r or any(v is None for v in r.values()):
                raise InputError("Malformed CSV row")
            rows.append(r)
        return rows


def number(v, name="metric", minimum=0):
    try:
        n = float(v)
    except (ValueError, TypeError):
        raise InputError(f"Missing or invalid {name}") from None
    if isinstance(v, bool) or not math.isfinite(n) or (minimum is not None and n < minimum):
        raise InputError(f"Invalid {name}")
    return n


def key_url(url):
    # No implied www, protocol, path or trailing-slash equivalence. Drop only fragments.
    if not isinstance(url, str):
        raise InputError("Expected HTTP(S) URL")
    u = urlsplit(url)
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or any(ord(c) < 32 for c in url):
        raise InputError("Expected HTTP(S) URL without credentials")
    port = u.port
    host = u.hostname.lower()
    host = "[" + host + "]" if ":" in host else host
    if port and port != (443 if u.scheme == "https" else 80):
        host += ":" + str(port)
    return urlunsplit((u.scheme, host, u.path or "/", u.query, ""))


def optional_url(url):
    try:
        return key_url(url)
    except (ValueError,TypeError):
        return None


def origin(url):
    u = urlsplit(key_url(url))
    return f"{u.scheme}://{u.netloc}"


def bare(host):
    """example.com and www.example.com are the same site for rankings, citations and provider lookups."""
    return host[4:] if host.startswith("www.") else host


def domain(value):
    value = bare(value.strip().lower().rstrip("."))
    if len(value) > 253 or not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\.[a-z0-9-]+", value):
        raise InputError("Use an ASCII/punycode domain, without protocol or path")
    if any(not label or label.startswith("-") or label.endswith("-") or len(label) > 63 for label in value.split(".")):
        raise InputError("Invalid domain labels")
    return value


def matches(host, target, subdomains=False):
    host = bare((host or "").lower().rstrip("."))
    return host == target or (subdomains and host.endswith("." + target))


def dates(start, end):
    a, b = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
    if a > b:
        raise InputError("start must precede end")
    return a, b


def envelope(kind, metadata, rows, **extra):
    return {"schema": 1, "kind": kind, "metadata": metadata, "rows": rows, **extra}


def emit(data, args):
    raw = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False)
    if args.out:
        # Exclusive create, avoiding accidental replacement or following existing symlinks.
        with open(args.out, "x", encoding="utf-8") as f:
            f.write(raw + "\n")
    else:
        print(raw)


# -------------------------------------------------------------------------------- GSC opportunities

GSC = ("page", "query", "clicks", "impressions", "position")


def aggregate_gsc(rows, keys):
    out = {}
    seen = set()
    for r in rows:
        # Input is an already segmented page/query export, not arbitrary pivoted data.
        if set(r) - {"page", "query", "clicks", "impressions", "position", "ctr"}:
            raise InputError("Use a page,query GSC export without extra dimensions; segment upstream")
        page, query = optional_url(r["page"]), kd.unguard(r["query"]).strip()
        if not query or page is None:  # e.g. android-app:// pages: not web URLs
            continue
        # Google reports jump links (/page#section) as separate rows: added up, not duplicates.
        identity = (r["page"], query)
        if identity in seen:
            raise InputError("Repeated page/query pair; export a single segment and date range")
        seen.add(identity)
        k = tuple({"page": page, "query": query}[key] for key in keys)
        clicks, impr, pos = (number(r[x], x) for x in ("clicks", "impressions", "position"))
        if clicks > impr or (impr and pos < 1):
            raise InputError("Inconsistent Search Console metrics")
        a = out.setdefault(k, {"clicks": 0.0, "impressions": 0.0, "weighted_pos": 0.0})
        a["clicks"] += clicks
        a["impressions"] += impr
        a["weighted_pos"] += pos * impr
    return {k: {"clicks": a["clicks"], "impressions": a["impressions"],
                "position": round(a["weighted_pos"] / a["impressions"], 3) if a["impressions"] else None,
                "ctr": a["clicks"] / a["impressions"] if a["impressions"] else None}
            for k, a in out.items()}


def band(pos):
    if pos is None:
        return None
    for low, high in ((1, 3), (3, 5), (5, 10), (10, 20), (20, 50), (50, 1_000_000)):
        if low <= pos < high:
            return f"{low}–<{high}"
    return None


def opportunities(rows, previous=None, min_impressions=100, limit=100):
    agg = aggregate_gsc(rows, ("page", "query"))
    prev = aggregate_gsc(previous, ("page", "query")) if previous is not None else {}
    peers, queries = defaultdict(lambda: [0,0.0,0.0]), defaultdict(list)
    for (page, query), a in agg.items():
        if a["impressions"] >= min_impressions:
            peer = peers[band(a["position"])]
            peer[0]+=1; peer[1]+=a["impressions"]; peer[2]+=a["clicks"]
            queries[query].append((page, a))
    quick, ctr, overlap, decline, missing = [], [], [], [], []
    for (page, query), a in agg.items():
        if a["impressions"] < min_impressions:
            continue
        rec = {"page": page, "query": query, **a}
        if a["position"] is not None and 4 <= a["position"] <= 20:
            quick.append(rec)
        n, imp, clicks = peers[band(a["position"])]
        n-=1; imp-=a["impressions"]; clicks-=a["clicks"]
        if n >= 5 and imp >= 5 * min_impressions:
            baseline = clicks / imp
            if a["ctr"] is not None and baseline > 0 and a["ctr"] < .7 * baseline:
                ctr.append({**rec, "peer_ctr": round(baseline, 5), "peer_rows": n,
                            "peer_impressions": imp, "gap_clicks_if_peer_ctr": round((baseline-a["ctr"])*a["impressions"], 2)})
    for query, records in queries.items():
        if len(records) < 2:
            continue
        records.sort(key=lambda t: -t[1]["impressions"])
        total = sum(v["impressions"] for _,v in records)
        if records[1][1]["impressions"] >= .2*total:
            overlap.append({"query": query, "total_page_impressions": total,
                            "pages": [{"page": p, **v} for p,v in records]})
    for k, a in prev.items():
        if a["impressions"] < min_impressions or a["clicks"] < 10:
            continue
        b = agg.get(k)
        if b is None:
            missing.append({"page": k[0], "query": k[1], "prior_clicks": a["clicks"], "state": "not_returned"})
        elif b["clicks"] <= .7*a["clicks"]:
            decline.append({"page": k[0], "query": k[1], "before": a, "after": b,
                            "click_loss": a["clicks"]-b["clicks"]})
    def top(rows, field):
        return sorted(rows, key=lambda a: (-a[field], str(a.get("query")), str(a.get("page"))))[:limit]
    return {"quick_wins": top(quick,"impressions"), "low_ctr_candidates": top(ctr,"gap_clicks_if_peer_ctr"),
            "possible_cannibalization": top(overlap,"total_page_impressions"),
            "decline_candidates": top(decline,"click_loss"), "not_returned_in_current": top(missing,"prior_clicks"),
            "counts": {"quick_wins":len(quick), "low_ctr_candidates":len(ctr), "possible_cannibalization":len(overlap),
                       "decline_candidates":len(decline), "not_returned_in_current":len(missing)},
            "coverage": {"pairs":len(agg), "pairs_with_min_impressions":sum(x["impressions"]>=min_impressions for x in agg.values()),
                         "min_impressions":min_impressions},
            "limitations": ["Pairs under min_impressions are left out: on a small site lower --min-impressions before concluding there is nothing.",
                            "Search Console page-level averages and returned queries are not a complete ranking history.",
                            "Peer CTR is an internal heuristic, not a Google benchmark or forecast; verify intent, brand, SERP features and device.",
                            "Multiple URLs for a query are not proof of harmful cannibalization; verify time/device and intended page.",
                            "Missing rows are unknown, not zero. Decline comparisons need equivalent non-overlapping cohorts and dates."]}


def cmd_opportunities(a):
    rows = read_csv(a.gsc, GSC)
    previous = read_csv(a.previous, GSC) if a.previous else None
    if rows and all(optional_url(r["page"]) is None for r in rows):
        raise InputError("No web URLs in the page column")
    start, end = dates(a.start, a.end)
    if previous is not None:
        if not a.previous_start or not a.previous_end:
            raise InputError("Provide both previous dates")
        p, q = dates(a.previous_start, a.previous_end)
        if q >= start or end-start != q-p:
            raise InputError("Prior period must be earlier, non-overlapping and equal length")
    emit({"kind":"opportunities", "segment":a.segment, "period":[a.start,a.end],
          "previous_period":[a.previous_start,a.previous_end] if previous is not None else None,
          **opportunities(rows, previous, a.min_impressions, a.limit)}, a)


# -------------------------------------------------------------------------------- graph + content
def pages(data):
    raw = data.get("pages")
    if not isinstance(raw, list) or not raw or len(raw)>MAX_PAGES:
        raise InputError(f"Audit must contain 1..{MAX_PAGES} sampled pages")
    out = {}
    for p in raw:
        k = key_url(p["url"])
        if k in out:
            raise InputError("Duplicate audited request URL")
        out[k] = p
    return out


def eligible(p):
    if p.get("status") != 200 or p.get("noindex") or p.get("html_parsed") is False:
        return False
    if not p.get("title") and not p.get("words") and not p.get("html_parsed"):
        return False
    final = key_url(p["final_url"])
    return not p.get("canonical") or optional_url(p["canonical"]) == final


def eligible_nodes(sampled):
    # A parsed redirect target is represented by its final URL; a second unparsed alias is not a node.
    valid = {}
    for p in sampled.values():
        if eligible(p):
            valid[key_url(p["final_url"])] = p
    return valid


def title_terms(p):
    title = str(p.get("title") or "") + " " + " ".join(str(h) for h in p.get("h1", []))
    return set(re.findall(r"[^\W\d_]{3,48}", title.casefold())) - STOP


def term_counts(p):
    s = p.get("content_signals") or {}
    if s.get("method") != "served-lexical-v1" or number(s.get("word_count",0)) < 50:
        return {}
    raw = s.get("terms", {})
    if not isinstance(raw, dict) or len(raw)>100:
        raise InputError("Invalid content signals")
    return {k: number(v,"term count") for k,v in raw.items() if isinstance(k,str) and len(k)<=48 and k not in STOP}


def cosine(a,b):
    if not a or not b:
        return 0.0
    return sum(a[k]*b[k] for k in a.keys() & b.keys()) / (math.sqrt(sum(v*v for v in a.values()))*math.sqrt(sum(v*v for v in b.values()))) if any(a.values()) and any(b.values()) else 0.0


PAGINATED = re.compile(r"/(?:page|pagina|p)/\d+/?$|[?&](?:page|paged|pagina|p)=\d+", re.I)


def graph(data, limit=100):
    sampled = pages(data)
    valid = eligible_nodes(sampled)
    edges = defaultdict(set)
    existing = defaultdict(set)
    inbound = defaultdict(set)
    unobserved, skipped, redirected = set(), 0, 0
    # A link to a URL that redirects is a link to where it ends up.
    final = {k:key_url(p["final_url"]) for k,p in sampled.items() if p.get("status")==200}
    for k,p in valid.items():
        for link in p.get("internal_links", []):
            dest = optional_url(link[0])
            if dest is None:
                skipped+=1
                continue
            if final.get(dest,dest)!=dest:
                dest = final[dest]
                redirected+=1
            existing[k].add(dest)
            if dest == k or origin(dest)!=origin(k) or {"nofollow","ugc","sponsored"} & set(str(link[2]).lower().split()):
                skipped+=1
                continue
            if dest not in sampled and dest not in valid:
                unobserved.add(dest)
            if dest in valid:
                edges[k].add(dest)
                inbound[dest].add(k)
    title_sets = {k:title_terms(p) for k,p in valid.items()}
    origins = {k:origin(k) for k in valid}
    content = {k:term_counts(p) for k,p in valid.items()}
    langs = {k:str(p.get("lang") or "").lower().split("-")[0] for k,p in valid.items()}
    # Terms used across the site (brand, main service, template words) say nothing about a specific link.
    # A page group in one language is the right yardstick: the same word is rare in the other one.
    groups, used = defaultdict(int), defaultdict(int)
    for k in valid:
        groups[langs[k]]+=1
        for term in title_sets[k] | set(content[k]):
            used[(langs[k],term)]+=1
    def weight(lang,term):
        total,n=groups[lang],used[(lang,term)]
        return 0.0 if total>=10 and n>.3*total else math.log(1+total/max(1,n))
    per_destination = defaultdict(list)
    listing = {k for k in valid if PAGINATED.search(k)}  # /blog/page/3 changes with every post
    for src,p in valid.items():
        if src in listing:
            continue
        tokens = set(content[src]) or title_sets[src]
        for dest,q in valid.items():
            if src == dest or dest in listing or dest in existing[src] or origins[dest]!=origins[src]:
                continue
            if langs[src] and langs[dest] and langs[src]!=langs[dest]:
                continue
            lang = langs[dest]
            shared = {t:weight(lang,t) for t in tokens & title_sets[dest]}
            shared = {t:w for t,w in shared.items() if w}
            if len(shared) < 2:
                continue
            overlap = len(shared)/len(title_sets[dest])
            if overlap < .3:
                continue
            rec = {"source":src,"destination":dest,"proposed_anchor":str(q.get("title") or "")[:120],
                   "shared_terms":sorted(shared),"destination_inlinks":len(inbound[dest]),
                   "title_term_coverage":round(overlap,3),"relevance":round(sum(shared.values()),3),
                   "evidence":"served content terms" if content[src] else "titles/headings only"}
            best = per_destination[dest]
            best.append(rec)
            # The three most relevant sources per destination: a list of actions, not every possible pair.
            best.sort(key=lambda r:(-r["relevance"],-r["title_term_coverage"],r["source"]))
            del best[3:]
    proposals=heapq.nsmallest(limit,(r for best in per_destination.values() for r in best),
                              key=lambda r:(r["destination_inlinks"],r["destination"],-r["relevance"],r["source"]))
    return {"kind":"internal_graph","sampled_pages":len(sampled),"eligible_pages":len(valid),
            "edges":[{"source":k,"destination":v} for k in sorted(edges) for v in sorted(edges[k])],
            "nodes":[{"url":k,"inlinks":len(inbound[k]),"outlinks":len(edges[k]),"crawl_depth":valid[k].get("depth")} for k in sorted(valid)],
            "unobserved_destinations":len(unobserved),"skipped_edges":skipped,"links_via_redirect":redirected,"recommendations":proposals[:limit],
            "limitations":["Graph is of sampled, parsed, same-origin 200 self-canonical (or no canonical) HTML pages. Not full site or Google PageRank.",
                           "Zero inbound links in the sample is not proof of an orphan.",
                           "Suggestions stay within one language and ignore terms common to the whole site; at most three sources per destination.",
                           "Suggested anchors use destination title and lexical overlap; check actual context, usability and existing navigation before changing code."]}


def content_review(data, threshold=.85, limit=100):
    valid = eligible_nodes(pages(data))
    terms = {k:term_counts(p) for k,p in valid.items()}
    keys = sorted(k for k in valid if terms[k])
    count=0
    def candidates():
        nonlocal count
        for i,k in enumerate(keys):
            for other in keys[i+1:]:
                p,q = valid[k]["content_signals"],valid[other]["content_signals"]
                exact = bool(p.get("sha256") and p.get("sha256")==q.get("sha256"))
                sim = cosine(terms[k],terms[other])
                if exact or sim>=threshold:
                    count+=1
                    yield {"url":k,"other_url":other,"lexical_similarity":round(sim,4),
                           "same_normalized_word_fingerprint":exact,"review":"Check intent, canonical, locale and template boilerplate before consolidation."}
    dup=heapq.nsmallest(limit,candidates(),key=lambda r:(not r["same_normalized_word_fingerprint"],-r["lexical_similarity"],r["url"],r["other_url"]))
    return {"kind":"content_review","eligible_pages":len(valid),"pages_with_signals":len(keys),
            "unmeasured_pages":len(valid)-len(keys),"near_duplicate_candidates":dup[:limit],"candidate_count":count,
            "limitations":["Opt-in served-text lexical approximation (not semantic embeddings, visible/rendered text or plagiarism detection).",
                           "No content signals means unmeasured, not no duplicates. Use --content-signals on authorised crawl.",
                           "A similarity threshold is a review heuristic. Do not merge distinct locales, variants, or valid intents automatically."]}


def cmd_graph(a):
    emit(graph(read_json(a.audit),a.limit),a)


def query_terms(q):
    return set(re.findall(r"[^\W\d_]{3,48}",q.casefold()))-STOP


def intent_review(data,gsc=None,gap=None,limit=100):
    valid=eligible_nodes(pages(data))
    tokens={k:title_terms(p)|set(term_counts(p)) for k,p in valid.items()}
    review=[]; gaps=[]; unknown=[]
    if gsc is not None:
        for (page,query),r in aggregate_gsc(gsc,("page","query")).items():
            if r["impressions"]<100 or len(query_terms(query))<2:
                continue
            if page not in tokens:
                unknown.append({"page":page,"query":query,"impressions":r["impressions"],"reason":"page not observed/eligible"})
                continue
            shared=query_terms(query)&tokens[page]
            if not shared:
                review.append({"page":page,"query":query,**r,"shared_terms":[],"reason":"no lexical overlap; compare SERP intent and actual page"})
    if gap is not None:
        if gap.get("kind")!="keyword-gap" or not isinstance(gap.get("rows"),list) or len(gap["rows"])>10_000:
            raise InputError("Expected bounded keyword-gap export")
        grouped=defaultdict(list)
        for r in gap["rows"]:
            grouped[r["keyword"]].append(r)
        # Reuse an inverted term index instead of scanning the full crawl per query.
        index=defaultdict(set)
        for k,terms in tokens.items():
            for term in terms:
                index[term].add(k)
        for q,records in grouped.items():
            qt=query_terms(q)
            if len(qt)<2:
                continue
            counts=defaultdict(int)
            for term in qt:
                for k in index[term]:
                    counts[k]+=1
            near=sorted(counts,key=lambda k:(-counts[k],k))[:3]
            volumes=[number(r["search_volume"]) for r in records if r.get("search_volume") is not None]
            gaps.append({"keyword":q,"provider_volume":max(volumes,default=None),
                         "competitors":sorted(set(r["domain"] for r in records)),
                         "possible_existing_pages":[{"url":k,"term_coverage":round(counts[k]/len(qt),3)} for k in near],
                         "state":"review_existing_pages" if near else "no_lexical_match_in_sample"})
    gaps.sort(key=lambda r:(r["state"]!="no_lexical_match_in_sample",-(r["provider_volume"] or 0),r["keyword"]))
    return {"intent_review_candidates":sorted(review,key=lambda r:-r["impressions"])[:limit],
            "unobserved_query_pages":sorted(unknown,key=lambda r:-r["impressions"])[:limit],
            "topic_gap_review_candidates":gaps[:limit],
            "intent_limitations":["Lexical mismatch is not proof of wrong intent; synonyms, language and rendered content may explain it.",
                                  "Review real SERPs and pages manually/with the skill; no automatic deletion, rewrite or new page."]}


def cmd_content(a):
    data=read_json(a.audit)
    result=content_review(data,a.threshold,a.limit)
    if a.gsc or a.gap:
        result.update(intent_review(data,read_csv(a.gsc,GSC) if a.gsc else None,read_json(a.gap) if a.gap else None,a.limit))
    emit(result,a)


# -------------------------------------------------------------------------------- competitive acquisition

def result_items(tasks):
    if not tasks or any(not t.get("result") for t in tasks):
        raise InputError("Provider returned no result payload; cannot infer zero")
    for t in tasks:
        for result in t["result"]:
            for item in result.get("items") or []:
                yield item


def labs_plan(a):
    common = {"location_code":a.location_code,"language_code":a.language_code,"limit":a.limit,"item_types":["organic"]}
    if a.cmd=="competitors":
        return [(LABS+"competitors_domain/live",{"target":domain(a.domain),"exclude_top_domains":True,**common})]
    if a.cmd=="ranked-keywords":
        return [(LABS+"ranked_keywords/live",{"target":domain(a.domain),**common})]
    target = domain(a.domain)
    rivals = list(dict.fromkeys(domain(x) for x in a.competitor))
    if target in rivals or len(rivals)>10:
        raise InputError("Choose 1–10 distinct competitors other than own domain")
    return [(LABS+"domain_intersection/live",{"target1":r,"target2":target,"intersections":False,**common}) for r in rivals]


def labs_records(cmd, tasks, task):
    rows=[]
    for it in result_items(tasks):
        if cmd=="competitors":
            if bare(str(it.get("domain") or "").lower())==task["target"]:  # the provider lists the domain itself first
                continue
            rows.append({"domain":it.get("domain"),"intersections":it.get("intersections"),
                         "avg_position":it.get("avg_position"),"intersecting_metrics":it.get("metrics"),"full_domain_metrics":it.get("full_domain_metrics")})
            continue
        info=it.get("keyword_data") or it
        kw=info.get("keyword")
        ki=info.get("keyword_info") or {}
        kp=info.get("keyword_properties") or {}
        item=it.get("ranked_serp_element") or it.get("first_domain_serp_element") or {}
        item=item.get("serp_item") or item
        if not kw or item.get("type") not in (None,"organic"):
            continue
        rows.append({"keyword":kw,"domain":task.get("target") or task["target1"],"own_domain":task.get("target2"),
                     "search_volume":ki.get("search_volume"),"cpc":ki.get("cpc"),"keyword_difficulty":kp.get("keyword_difficulty"),
                     "main_intent":(info.get("search_intent_info") or {}).get("main_intent"),"position":item.get("rank_group"),
                     "url":item.get("url")})
    return rows


def require_paid(a, plan):
    if a.max_requests < 1 or len(plan)>a.max_requests:
        raise InputError("Explicit paid request cap exceeded")
    # Do not let an externally supplied API base redirect credentials to a third party.
    destination=urlsplit(kd.DFS_BASE)
    if not ((destination.scheme=="https" and destination.hostname in ("api.dataforseo.com","sandbox.dataforseo.com")
             and destination.port in (None,443) and destination.path.rstrip("/")=="/v3")
            or (destination.scheme=="http" and destination.hostname in ("127.0.0.1","localhost","::1")
                and os.environ.get("SEO_PRO_TEST_LOOPBACK")=="1")) or destination.username or destination.password or destination.query or destination.fragment:
        raise InputError("DataForSEO base must be an official endpoint (explicit test loopback only)")
    if a.dry_run:
        kd._dry(a,plan)
        print("Provider pricing can include returned rows or SERP pages; request cap is not a hard spend cap.",file=sys.stderr)
        return False
    if not a.allow_paid:
        raise InputError("Paid request: run --dry-run first, follow the spending rule in SKILL.md, then pass --allow-paid")
    if a.out:  # prove the result can be saved before paying for it
        try:
            with open(a.out,"x",encoding="utf-8"):
                pass
            os.unlink(a.out)
        except OSError as e:
            raise InputError(f"Cannot write --out ({type(e).__name__}); nothing was requested") from None
    return True


def paid_run(a, plan, parse):
    """Send the plan in order. A failure stops it, but what was already paid for is kept and marked partial."""
    meter, rows, failure = kd.Meter(a), [], {}
    for i,(endpoint,task) in enumerate(plan):
        if i:
            time.sleep(a.pause)
        try:
            rows.extend(parse(meter.post(endpoint,task,a.cmd),task))
        except (sd.ApiError,InputError) as e:
            if not rows:
                meter.summary()
                raise
            print(f"error: {e}; saving the {len(rows)} rows obtained, the rest is pending",file=sys.stderr)
            failure={"partial":True,"error":str(e),"pending":[{k:t[k] for k in ("keyword","target","target1","target2") if k in t} for _,t in plan[i:]]}
            break
    meter.summary()
    return rows, meter.total, failure


def cmd_labs(a):
    plan=labs_plan(a)
    if not require_paid(a,plan):
        return
    rows,cost,failure=paid_run(a,plan,lambda tasks,task:labs_records(a.cmd,tasks,task))
    emit(envelope(a.cmd,{"domain":domain(a.domain),"location_code":a.location_code,"language_code":a.language_code,
                         "limit_per_request":a.limit,"source":"DataForSEO Labs sample"},rows,
                  reported_cost_usd=cost,**failure,limitations=["Third-party indexed sample, not exhaustive live rankings or measured traffic.",
                    "Keyword gap means absent from provider's sampled intersection, not proof the domain never ranks. CPC/volume/intent are provider metrics."]),a)
    return 2 if failure else 0


def cmd_backlinks(a):
    targets=sorted(set(domain(d) for d in a.domain))
    if len(targets)>10:
        raise InputError("At most 10 domains")
    plan=[("/backlinks/summary/live",{"target":d,"exclude_internal_backlinks":True}) for d in targets]
    if not require_paid(a,plan):
        return
    def parse(tasks,task):
        records=[r for t in tasks for r in (t.get("result") or [])]
        if len(records)!=1:
            raise InputError("Backlinks summary missing or ambiguous")
        r=records[0]
        return [{"domain":task["target"],**{k:r.get(k) for k in ("rank","backlinks","referring_domains","referring_main_domains","referring_pages","broken_backlinks","broken_pages","backlinks_spam_score")}}]
    rows,cost,failure=paid_run(a,plan,parse)
    emit(envelope("backlinks-summary",{"source":"DataForSEO Backlinks summary","rank_scale":"provider default 0–1000","exclude_internal_backlinks":True},rows,
                  reported_cost_usd=cost,**failure,limitations=["Third-party crawled database; vendor rank/spam scores are not Google metrics. Never disavow or buy links based only on these metrics."]),a)
    return 2 if failure else 0


# -------------------------------------------------------------------------------- ranking observations

def panel_file(path):
    if Path(path).stat().st_size > 1_000_000:
        raise InputError("Panel file too large")
    with open(path,encoding="utf-8-sig") as f:
        values=list(dict.fromkeys(" ".join(line.strip().casefold().split()) for line in f if line.strip() and not line.startswith("#")))
    if not values or len(values)>MAX_PANEL or any(len(x)>700 for x in values):
        raise InputError("Panel must contain 1–500 distinct non-empty lines of at most 700 characters")
    return sorted(values)


def rank_observation(keyword, results, targets, depth, subdomains):
    results=[r for r in results if isinstance(r.get("position"),int) and 1<=r["position"]<=depth]
    unresolved=any(r.get("unresolved") or not r.get("domain") for r in results)
    observed_counts=defaultdict(int)
    for r in results:
        observed_counts[r["position"]]+=1
    positions={r["position"] for r in results if not r.get("unresolved") and r.get("domain") and observed_counts[r["position"]]==1}
    # A page of Google rarely holds exactly `depth` organic results, so "absent" means absent from the
    # unbroken run 1..n actually seen; observed_positions says how long it was.
    unbroken=not unresolved and bool(positions) and positions==set(range(1,max(positions)+1)) and max(observed_counts)==max(positions)
    complete=unbroken and len(positions)==depth
    out=[]
    for d in targets:
        hits=[r for r in results if not r.get("unresolved") and matches(r.get("domain"),d,subdomains)]
        best=min(hits,key=lambda r:r["position"]) if hits else None
        best_confirmed=best is not None and set(range(1,best["position"]+1))<=positions
        out.append({"keyword":keyword,"domain":d,"position":best["position"] if best else None,"url":best["url"] if best else None,
                    "state":"observed" if best_confirmed else ("not_in_observed_depth" if unbroken else "unknown"),
                    "observed_positions":len(positions),"complete_depth":complete})
    return out


def cmd_rank(a):
    kws=panel_file(a.keywords_file)
    targets=sorted(set(domain(d) for d in a.domain))
    if len(targets)>10 or len(kws)>a.max_keywords:
        raise InputError("Too many keywords or domains")
    plan=[(kd.EP_SERP,{"keyword":k,"location_code":a.location_code,"language_code":a.language_code,
                      "device":a.device,"depth":a.depth,"resolve_goto_urls":True}) for k in kws]
    if not require_paid(a,plan):
        return
    rows,cost,failure=paid_run(a,plan,lambda tasks,task:rank_observation(
        task["keyword"],kd.parse_serp(tasks,task["keyword"],a.depth),targets,a.depth,a.subdomains))
    emit(envelope("rank",{"location_code":a.location_code,"language_code":a.language_code,"device":a.device,"depth":a.depth,
                         "domains":targets,"subdomains":a.subdomains,"panel":kws,"source":"DataForSEO Google organic live; rank_group"},
                  rows,observed_at=dt.datetime.now(dt.timezone.utc).isoformat(),reported_cost_usd=cost,**failure),a)
    return 2 if failure else 0


# -------------------------------------------------------------------------------- AI visibility panel (offline)
def question_key(q):
    return " ".join(str(q or "").casefold().split())


def response_date(value):
    if not isinstance(value,str):
        return None
    try:
        value=re.sub(r"\s+([+-]\d{2}:\d{2})$",r"\1",value.strip()).replace("Z","+00:00")
        date=dt.datetime.fromisoformat(value)
        if date.tzinfo is None:
            return None
        return date.astimezone(dt.timezone.utc).isoformat()
    except ValueError:
        return None


def geo_panel(rows, panel, targets, platform, subdomains=False, cutoff=None, as_of=None):
    if not isinstance(rows,list) or len(rows)>MAX_ROWS:
        raise InputError("Expected ai-mentions JSON list")
    grouped=defaultdict(list)
    for r in rows:
        if r.get("platform") != platform:
            continue
        grouped[question_key(r.get("question"))].append(r)
    result=[]
    for q in panel:
        group=grouped[q]
        # The provider's refreshed date is essential; don't count repeated cached answers as fresh.
        dated=[(response_date(r.get("last_response_at")),r) for r in group]
        latest=max((date for date,r in dated if date),default=None)
        latest_rows=[r for date,r in dated if date and date==latest]
        signatures={json.dumps(r.get("sources"),sort_keys=True,ensure_ascii=False) for r in latest_rows}
        observed=len(signatures)==1 and bool(latest_rows) and all(isinstance(r.get("sources"),list) and (r.get("sources_available") is True or (r.get("sources_available") is None and r["sources"])) for r in latest_rows)
        sources=latest_rows[0]["sources"] if observed else []
        invalid_sources=False
        citation_domains=set()
        for src in sources:
            raw=src.get("url")
            try:
                host=urlsplit(key_url(raw)).hostname if raw else domain(src.get("domain") or "")
                citation_domains.add(host)
            except (ValueError,TypeError):
                invalid_sources=True
        observed=observed and not invalid_sources
        stale=observed and cutoff is not None and dt.date.fromisoformat(latest[:10])<cutoff
        future=observed and as_of is not None and dt.date.fromisoformat(latest[:10])>as_of
        observed=observed and not stale and not future
        result.append({"question":q,"state":"observed" if observed else ("stale" if stale else "unknown"),"last_response_at":latest,
                       "cited_domains":sorted(citation_domains) if observed else [],
                       "sources":[{k:src.get(k) for k in ("url","domain","position")} for src in sources] if observed else [],
                       "citations":{d:any(matches(h,d,subdomains) for h in citation_domains) if observed else None for d in targets}})
    observed=[r for r in result if r["state"]=="observed"]
    counts={d:sum(r["citations"][d] is True for r in observed) for d in targets}
    total=sum(counts.values())
    summary=[{"domain":d,"cited_questions":counts[d],"citation_rate_observed":counts[d]/len(observed) if observed else None,
              "share_of_tracked_domain_citations":counts[d]/total if total else None} for d in targets]
    return result,summary


def cmd_geo(a):
    panel=panel_file(a.questions_file)
    targets=sorted(set(domain(x) for x in a.domain))
    if a.platform=="chat_gpt" and (a.location_code,a.language_code)!=(2840,"en"):
        raise InputError("Current DataForSEO ChatGPT export is US English only; check provider support before changing")
    if len(targets)>10:
        raise InputError("Use at most 10 tracked domains")
    day=dt.date.fromisoformat(a.as_of) if a.as_of else dt.datetime.now(dt.timezone.utc).date()
    if not 1<=a.max_age_days<=3650:
        raise InputError("max-age-days must be 1..3650")
    try:
        mentions=read_json(a.mentions)
    except json.JSONDecodeError:
        raise InputError("--mentions must be JSON: export it with keyword_data.py ai-mentions --format json") from None
    rows,summary=geo_panel(mentions,panel,targets,a.platform,a.subdomains,day-dt.timedelta(days=a.max_age_days),day)
    emit(envelope("geo",{"source":"DataForSEO LLM Mentions export (topic-sampled)","platform":a.platform,
                         "location_code":a.location_code,"language_code":a.language_code,"panel":panel,"domains":targets,
                         "subdomains":a.subdomains,"max_age_days":a.max_age_days},rows,summary=summary,as_of=day.isoformat(),
                  coverage={"observed":sum(x["state"]=="observed" for x in rows),"panel":len(panel),"stale":sum(x["state"]=="stale" for x in rows)},
                  limitations=["Use one identical broad topic export per observation, not a source-filtered export per rival.",
                               "No result or ambiguous response is unknown, not an uncited answer.",
                               "Rates are among observed panel questions; share is relative to selected domains, not total AI market share. Refresh dates may be stale."]),a)


# -------------------------------------------------------------------------------- GA4 and commercial outcomes

def ga4_report(a):
    if not re.fullmatch(r"[1-9][0-9]{0,20}",a.property):
        raise InputError("GA4 property must be its numeric ID")
    start,end=dates(a.start,a.end)
    token=os.environ.get("GA4_ACCESS_TOKEN")
    if not token:
        raise InputError("Set GA4_ACCESS_TOKEN using analytics.readonly credentials")
    fields=["sessions","keyEvents","totalRevenue"]
    payload={"dateRanges":[{"startDate":a.start,"endDate":a.end}],"dimensions":[{"name":"landingPage"}],
             "metrics":[{"name":x} for x in fields],
             "dimensionFilter":{"filter":{"fieldName":"sessionDefaultChannelGroup","stringFilter":{"matchType":"EXACT","value":"Organic Search"}}},
             "limit":min(a.max_rows,1000),"offset":0,"orderBys":[{"dimension":{"dimensionName":"landingPage"}}]}
    rows=[]; meta={}; total=None
    while True:
        response=sd._request(f"https://analyticsdata.googleapis.com/v1beta/properties/{a.property}:runReport","POST",
                             payload,{"Authorization":"Bearer "+token})
        if [x.get("name") for x in response.get("dimensionHeaders",[])]!=["landingPage"] or [x.get("name") for x in response.get("metricHeaders",[])]!=fields:
            raise InputError("Unexpected GA4 report columns")
        if total is None:
            total=response.get("rowCount",0)
            meta=response.get("metadata") or {}
        batch=response.get("rows",[])
        for r in batch:
            path=r["dimensionValues"][0]["value"]
            if len(r["dimensionValues"])!=1 or len(r["metricValues"])!=3:
                raise InputError("Unexpected GA4 row shape")
            values=[number(v["value"],f,minimum=None if f=="totalRevenue" else 0) for f,v in zip(fields,r["metricValues"])]
            if len(values)!=3:
                raise InputError("Unexpected GA4 metric values")
            rows.append({"landing_page":path,**dict(zip(fields,values))})
        if not batch or len(rows)>=total or len(rows)>=a.max_rows:
            break
        payload["offset"]=len(rows)
        payload["limit"]=min(1000,a.max_rows-len(rows))
    return envelope("ga4",{"property":a.property,"start":a.start,"end":a.end,"channel":"Organic Search",
                           "currency":meta.get("currencyCode"),"data_loss_from_other_row":meta.get("dataLossFromOtherRow"),
                           "subject_to_thresholding":meta.get("subjectToThresholding"),"sampling":meta.get("samplingMetadatas"),
                           "source":"GA4 Data API, session channel, landingPage without query string",
                           "total_rows":total,"complete":len(rows)>=total},rows[:a.max_rows])


def cmd_ga4(a):
    emit(ga4_report(a),a)


def business(gsc, ga4, site):
    base=origin(site)
    if ga4.get("kind")!="ga4" or ga4.get("metadata",{}).get("channel")!="Organic Search":
        raise InputError("Expected organic ga4 export")
    page_agg=aggregate_gsc(gsc,("page",))
    # Path join is intentional because GA4 landingPage strips query. Only an explicitly verified single-host property.
    search=defaultdict(lambda:{"gsc_clicks":0,"gsc_impressions":0,"url_variants":0})
    for (u,),r in page_agg.items():
        if origin(u)!=base:
            continue
        path=urlsplit(u).path
        search[path]["gsc_clicks"]+=r["clicks"]
        search[path]["gsc_impressions"]+=r["impressions"]
        search[path]["url_variants"]+=1
    analytics={}
    for r in ga4["rows"]:
        p=r["landing_page"]
        if not isinstance(p,str) or not p.startswith("/") or p.startswith("//") or "?" in p or "#" in p:
            continue  # unknown landing paths, not attributed
        if p in analytics:
            raise InputError("Duplicate GA4 landing page")
        analytics[p]={k:number(r[k],k,minimum=None if k=="totalRevenue" else 0) for k in ("sessions","keyEvents","totalRevenue")}
    output=[]
    for p in sorted(search.keys()|analytics.keys()):
        g=search.get(p)
        a=analytics.get(p)
        output.append({"landing_page":p,"search":g,"analytics":a,
                       "revenue_per_session":a["totalRevenue"]/a["sessions"] if a and a["sessions"] else None,
                       "key_events_per_session":a["keyEvents"]/a["sessions"] if a and a["sessions"] else None})
    output.sort(key=lambda r:(r["analytics"] is None,-(r["analytics"] or {}).get("totalRevenue",0),
                              -(r["analytics"] or {}).get("keyEvents",0),r["landing_page"]))
    return {"kind":"business","origin":base,"ga4_metadata":ga4["metadata"],"rows":output,
            "limitations":["Only matched path and authorised single-host property; GSC queries omitted/anonymized and clicks are not GA4 sessions.",
                           "GA4 organic attribution/key events are not settled revenue, unique converting sessions, or causal SEO uplift.",
                           "Unmatched rows stay null. Do not infer zero, assign revenue to keywords or merge hosts. Verify consent and tracking."]}


def cmd_business(a):
    ga4=read_json(a.ga4)
    if not a.single_host_confirmed:
        raise InputError("Verify the GA4 property is a single host before joining by landing path")
    dates(a.start,a.end)
    if (ga4.get("metadata",{}).get("start"),ga4.get("metadata",{}).get("end"))!=(a.start,a.end):
        raise InputError("GA4 and GSC export periods must agree")
    emit(business(read_csv(a.gsc,GSC),ga4,a.origin),a)


# -------------------------------------------------------------------------------- immutable local snapshots

def connect(path,write=False):
    p=Path(path)
    if p.is_symlink() or (p.exists() and not p.is_file()):
        raise InputError("Use a regular local SQLite file")
    if not write:
        if not p.is_file():
            raise InputError("Snapshot database not found")
        return sqlite3.connect(p.resolve().as_uri()+"?mode=ro",uri=True)
    if not p.exists():
        fd=os.open(str(p),os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
        os.close(fd)
    db=sqlite3.connect(path)
    db.execute("CREATE TABLE IF NOT EXISTS seo_snapshots_v1 (project TEXT NOT NULL, name TEXT NOT NULL, kind TEXT NOT NULL, created_utc TEXT NOT NULL, sha256 TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(project,name))")
    return db


@contextmanager
def db_connection(path,write=False):
    # SQLite's own context manager commits, but does not close the handle (important on Windows).
    db=connect(path,write)
    try:
        with db:
            yield db
    finally:
        db.close()


def validate_snapshot(data, kind):
    if kind=="audit":
        pages(data)
        if not isinstance(data.get("site",{}).get("measurement"),dict):
            raise InputError("Audit snapshots require v2 measurement metadata; rerun old audits")
    else:
        if data.get("kind")!=kind or data.get("schema")!=1 or not isinstance(data.get("metadata"),dict) or not isinstance(data.get("rows"),list):
            raise InputError("Invalid observation envelope")
        if len(data["rows"])>MAX_ROWS:
            raise InputError("Observation exceeds row cap")


def save_snapshot(a):
    data=read_json(a.input)
    validate_snapshot(data,a.kind)
    raw=json.dumps(data,ensure_ascii=False,sort_keys=True,allow_nan=False)
    digest=hashlib.sha256(raw.encode()).hexdigest()
    with db_connection(a.db,write=True) as db:
        try:
            db.execute("INSERT INTO seo_snapshots_v1 VALUES (?,?,?,?,?,?)",(a.project,a.name,a.kind,dt.datetime.now(dt.timezone.utc).isoformat(),digest,raw))
        except sqlite3.IntegrityError:
            raise InputError("Snapshot names are immutable within a project; choose a new name") from None
    print(json.dumps({"project":a.project,"name":a.name,"kind":a.kind,"sha256":digest}))


def list_snapshots(a):
    with db_connection(a.db) as db:
        rows=db.execute("SELECT name,kind,created_utc,sha256 FROM seo_snapshots_v1 WHERE project=? ORDER BY created_utc,name",(a.project,)).fetchall()
    emit([dict(zip(("name","kind","created_utc","sha256"),r)) for r in rows],a)


def load_snapshot(db, project, name):
    r=db.execute("SELECT kind,sha256,payload FROM seo_snapshots_v1 WHERE project=? AND name=?",(project,name)).fetchone()
    if not r:
        raise InputError("Unknown snapshot for this project")
    if hashlib.sha256(r[2].encode()).hexdigest()!=r[1]:
        raise InputError("Snapshot checksum mismatch")
    return r[0],json.loads(r[2])


ROBOTS_OPENNESS = {"blocked":0,"mostly blocked":1,"allowed":2}


def audit_diff(before,after):
    if before.get("version")!=after.get("version") or before.get("site",{}).get("measurement")!=after.get("site",{}).get("measurement"):
        raise InputError("Audit methodology changed; rerun like-for-like")
    if key_url(before["start"])!=key_url(after["start"]):
        raise InputError("Audit start URL changed")
    old,new=pages(before),pages(after)
    if not old.keys() & new.keys():
        raise InputError("No common observed requests to compare")
    changes=[]
    for url in sorted(old.keys() & new.keys()):
        p,q=old[url],new[url]
        # Page-level metadata cannot be compared when either fetch failed or parse was partial.
        fields=["status","final_url"]
        if p.get("html_parsed") and q.get("html_parsed"):
            fields += ["canonical","noindex","title","description","h1"]
        for field in fields:
            if p.get(field)!=q.get(field):
                regression=(field=="status" and p["status"]==200 and q["status"]!=200) or (field=="noindex" and not p.get("noindex") and q.get("noindex"))
                if field=="canonical" and p.get("canonical") and optional_url(p["canonical"])==key_url(p["final_url"]):
                    regression=not q.get("canonical") or optional_url(q["canonical"])!=key_url(q["final_url"])
                changes.append({"url":url,"field":field,"before":p.get(field),"after":q.get(field),"potential_regression":bool(regression)})
        if p.get("html_parsed") and q.get("html_parsed"):
            for name in ("canonical","title"):
                if bool(p.get(name)) and not q.get(name):
                    for row in reversed(changes):
                        if row["url"]==url and row["field"]==name:
                            row["potential_regression"]=True
                            break
    site_changes=[]
    for name in ("robots","sitemap"):
        p,q=before.get("site",{}).get(name),after.get("site",{}).get(name)
        if p!=q:
            regression=(name=="robots" and isinstance(p,dict) and isinstance(q,dict) and p.get("verified_rules") and q.get("verified_rules") and
                        any(ROBOTS_OPENNESS.get(q.get(scope),2)<ROBOTS_OPENNESS.get(p.get(scope),0) for scope in ("googlebot_scope","bingbot_scope")))
            site_changes.append({"field":name,"before":p,"after":q,"potential_regression":bool(regression),
                                 "review":"May reflect failed fetch or changed sample; inspect before action"})
    return {"kind":"audit_diff","common_urls":len(old.keys() & new.keys()),"changes":changes,"site_changes":site_changes,
            "only_before_unobserved_now":sorted(old.keys()-new.keys()),"only_after_newly_observed":sorted(new.keys()-old.keys()),
            "limitations":["Missing URLs may reflect sampling or changed links, not deletion. Validate intended indexability and release context."]}


def observation_diff(kind, before,after):
    if kind=="rank" and (not response_date(before.get("observed_at")) or not response_date(after.get("observed_at")) or response_date(after["observed_at"])<=response_date(before["observed_at"])):
        raise InputError("Rank observations must be dated and in chronological order")
    if before["metadata"]!=after["metadata"]:
        raise InputError("Panel/market/device/source differs; do not compare")
    if kind=="rank":
        key=lambda r:(r["keyword"],r["domain"])
    else:
        key=lambda r:r["question"]
    old={key(r):r for r in before["rows"]}
    new={key(r):r for r in after["rows"]}
    if len(old)!=len(before["rows"]) or len(new)!=len(after["rows"]):
        raise InputError("Duplicate observations")
    changes=[]
    for k in sorted(old.keys()&new.keys()):
        p,q=old[k],new[k]
        if kind=="rank":
            if p["state"]=="unknown" or q["state"]=="unknown":
                state="unknown"
            elif p["state"]==q["state"]=="observed":
                state="observed"
            else:
                state="depth_boundary_or_absence"
            changes.append({"keyword":k[0],"domain":k[1],"before":p,"after":q,"comparison":state,
                            "positions_gained":p["position"]-q["position"] if state=="observed" else None})
        else:
            fresh=p.get("last_response_at") and q.get("last_response_at") and q["last_response_at"]>p["last_response_at"]
            state="comparable_newer_response" if fresh and p["state"]==q["state"]=="observed" else "unknown_or_not_refreshed"
            changes.append({"question":k,"before":p,"after":q,"comparison":state,
                            "changed_citations":{d:{"before":p["citations"][d],"after":q["citations"][d]} for d in p["citations"] if p["citations"][d]!=q["citations"][d]} if state=="comparable_newer_response" else None})
    return {"kind":kind+"_diff","rows":changes,"only_before":sorted(old.keys()-new.keys()),"only_after":sorted(new.keys()-old.keys())}


def cmd_compare(a):
    with db_connection(a.db) as db:
        k,b=load_snapshot(db,a.project,a.before)
        other,c=load_snapshot(db,a.project,a.after)
    if k!=other:
        raise InputError("Cannot compare snapshot types")
    validate_snapshot(b,k); validate_snapshot(c,k)
    result=audit_diff(b,c) if k=="audit" else observation_diff(k,b,c)
    result.update({"project":a.project,"before_snapshot":a.before,"after_snapshot":a.after})
    emit(result,a)
    return 1 if a.fail_on_regression and k=="audit" and any(r["potential_regression"] for r in result["changes"]+result["site_changes"]) else 0


# -------------------------------------------------------------------------------- CLI
def output_arg(p):
    p.add_argument("--out",help="New output JSON path (existing files are never overwritten)")


def paid_args(p, cap=10):
    p.add_argument("--location-code",type=int,default=2724)
    p.add_argument("--language-code",default="es")
    p.add_argument("--dry-run",action="store_true")
    p.add_argument("--allow-paid",action="store_true")
    p.add_argument("--max-requests",type=int,default=cap)
    p.add_argument("--stop-after-cost",type=float,default=.5,help="Post-response USD threshold (default 0.50), not a guaranteed ceiling")
    p.add_argument("--pause",type=float,default=5)
    output_arg(p)


def store_args(p):
    p.add_argument("--db",required=True)
    p.add_argument("--project",required=True)


def main(argv=None):
    if hasattr(sys.stdout,"reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8",errors="replace")
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--version",action="version",version=__version__)
    sub=ap.add_subparsers(dest="cmd",required=True)
    p=sub.add_parser("opportunities")
    p.add_argument("--gsc",required=True); p.add_argument("--previous")
    p.add_argument("--start",required=True); p.add_argument("--end",required=True)
    p.add_argument("--previous-start"); p.add_argument("--previous-end")
    p.add_argument("--segment",required=True,help="Declared comparable source/market/device/search type/brand segment")
    p.add_argument("--min-impressions",type=int,default=100); p.add_argument("--limit",type=int,default=100)
    output_arg(p); p.set_defaults(fn=cmd_opportunities)
    for name,fn in (("graph",cmd_graph),("content-review",cmd_content)):
        p=sub.add_parser(name); p.add_argument("--audit",required=True); p.add_argument("--limit",type=int,default=100)
        if name=="content-review":
            p.add_argument("--threshold",type=float,default=.85)
            p.add_argument("--gsc",help="Optional page,query GSC export for intent review")
            p.add_argument("--gap",help="Optional keyword-gap JSON for topic coverage review")
        output_arg(p); p.set_defaults(fn=fn)
    for name in ("competitors","ranked-keywords","keyword-gap"):
        p=sub.add_parser(name); p.add_argument("--domain",required=True)
        if name=="keyword-gap":
            p.add_argument("--competitor",action="append",required=True)
        p.add_argument("--limit",type=int,default=100); paid_args(p); p.set_defaults(fn=cmd_labs)
    p=sub.add_parser("backlinks-summary"); p.add_argument("--domain",action="append",required=True); paid_args(p); p.set_defaults(fn=cmd_backlinks)
    p=sub.add_parser("rank-check"); p.add_argument("--domain",action="append",required=True)
    p.add_argument("--keywords-file",required=True); p.add_argument("--device",choices=("desktop","mobile"),default="desktop")
    p.add_argument("--depth",type=int,choices=(10,20,30,50,100),default=10)
    p.add_argument("--max-keywords",type=int,default=25); p.add_argument("--subdomains",action="store_true")
    paid_args(p,25); p.set_defaults(fn=cmd_rank)
    p=sub.add_parser("geo-panel"); p.add_argument("--mentions",required=True); p.add_argument("--questions-file",required=True)
    p.add_argument("--domain",action="append",required=True); p.add_argument("--platform",choices=("google","chat_gpt"),default="google")
    p.add_argument("--location-code",type=int,default=2724); p.add_argument("--language-code",default="es"); p.add_argument("--subdomains",action="store_true")
    p.add_argument("--max-age-days",type=int,default=90); p.add_argument("--as-of",help="UTC date for reproducible freshness; default today")
    output_arg(p); p.set_defaults(fn=cmd_geo)
    p=sub.add_parser("ga4"); p.add_argument("--property",required=True); p.add_argument("--start",required=True); p.add_argument("--end",required=True)
    p.add_argument("--max-rows",type=int,default=10000); output_arg(p); p.set_defaults(fn=cmd_ga4)
    p=sub.add_parser("business"); p.add_argument("--gsc",required=True); p.add_argument("--ga4",required=True); p.add_argument("--origin",required=True)
    p.add_argument("--start",required=True); p.add_argument("--end",required=True); p.add_argument("--single-host-confirmed",action="store_true")
    output_arg(p); p.set_defaults(fn=cmd_business)
    p=sub.add_parser("snapshot-save"); store_args(p); p.add_argument("--kind",choices=("audit","rank","geo"),required=True)
    p.add_argument("--name",required=True); p.add_argument("--input",required=True); p.set_defaults(fn=save_snapshot)
    p=sub.add_parser("snapshot-list"); store_args(p); output_arg(p); p.set_defaults(fn=list_snapshots)
    p=sub.add_parser("snapshot-compare"); store_args(p); p.add_argument("--before",required=True); p.add_argument("--after",required=True)
    p.add_argument("--fail-on-regression",action="store_true"); output_arg(p); p.set_defaults(fn=cmd_compare)
    a=ap.parse_args(argv)
    try:
        if hasattr(a,"location_code") and (a.location_code<1 or not re.fullmatch(r"[a-z]{2,3}(?:-[a-zA-Z]{2,4})?",a.language_code)):
            raise InputError("Invalid market/language code")
        if hasattr(a,"limit") and not 1<=a.limit<=1000:
            raise InputError("limit must be 1..1000")
        if hasattr(a,"threshold") and not .5<=a.threshold<=1:
            raise InputError("threshold must be .5..1")
        if hasattr(a,"min_impressions") and a.min_impressions<1:
            raise InputError("min-impressions must be positive")
        if hasattr(a,"max_rows") and not 1<=a.max_rows<=100_000:
            raise InputError("max-rows must be 1..100000")
        if hasattr(a,"pause") and (not math.isfinite(a.pause) or a.pause<0 or (a.stop_after_cost is not None and (not math.isfinite(a.stop_after_cost) or a.stop_after_cost<=0))):
            raise InputError("invalid pause or cost threshold")
        if getattr(a,"out",None) and Path(a.out).exists():
            raise InputError("Output already exists; choose a new path")
        return a.fn(a) or 0
    except (InputError,sd.ApiError,OSError,sqlite3.Error,ValueError,KeyError,TypeError,AttributeError) as e:
        # Never echo arbitrary scraped/API content or secret paths on malformed input.
        print("error: "+(str(e) if isinstance(e,(InputError,sd.ApiError)) else type(e).__name__),file=sys.stderr)
        return 2


if __name__=="__main__":
    sys.exit(main())
