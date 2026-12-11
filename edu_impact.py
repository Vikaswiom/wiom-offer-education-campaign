#!/usr/bin/env python3
"""
edu_impact.py — impact & analysis data for every CSP education in-app (belief break) built by
the csp-edu-agent. One config per creative in edu/campaigns/<key>.json, one output per creative
in edu/data/<key>.json, rendered by edu-impact.html?c=<key>. Runs from .github/workflows/edu-impact.yml.

PER CREATIVE (all counts are UNIQUE CSPs by profileData.cspid, test shop a0a0b1 dropped):
  reach      shown (CleverTap inApp_Shown whose campaign_id contains one of campaign_ids)
             -> attempted (the creative's ONE event, e.g. CSP_<Feature>_Quiz_Attempted)
             -> correct (prop is_correct == yes)
  belief     answer split by option, English share, median read / quiz seconds, daily
  impact     optional. edu/metrics/<key>.sql returns one row per business event:
                 CSP_ID, EVENT_TS ('YYYY-MM-DD HH:MI:SS' IST), OUTCOME (0|1)
             for every eligible CSP from {START} minus {PRE_DAYS} days. Each row is put in an arm:
                 attempted     CSP answered, row after their answer
                 shown_only    CSP was shown, never answered, row after first shown
                 not_shown     CSP never shown, row on/after go-live
                 pre           CSP answered, row in the PRE_DAYS before their answer
             Rate = OUTCOME mean per arm; difference vs not_shown with a two-proportion z-test.
             Rows are events, CSPs repeat — the p-value is optimistic; the page says so.
OUTPUT is counts and rates only. No CSP id ever leaves this script (public repo / page).

Secrets: CLEVERTAP_ACCOUNT / CLEVERTAP_PASSCODE (eu1), METABASE_API_KEY (impact only),
         EDU_SHEET_URLS (JSON {key: /exec url}; Sheet funnel, counts only, via ?action=stats).
Usage: python3 edu_impact.py [key ...]   (no key = every config with campaign ids)
"""
import collections
import glob
import json
import math
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

import fetch_ct_data as ct

IST = timezone(timedelta(hours=5, minutes=30))
ROOT = os.path.dirname(os.path.abspath(__file__))


def here(*p):
    return os.path.join(ROOT, *p)


def ts_of(rec):
    try:
        return datetime.strptime(str(rec.get("ts")), "%Y%m%d%H%M%S")
    except (TypeError, ValueError):
        return None


def who_of(rec):
    if not ct.identity_of(rec):          # drops a0a0b1 and profileless records
        return None
    c = ct.cspid_of(rec)
    return c.strip().lower() if c else None


def median(xs):
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    m = len(xs) // 2
    return xs[m] if len(xs) % 2 else round((xs[m - 1] + xs[m]) / 2, 1)


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def ztest(x1, n1, x2, n2):
    if not n1 or not n2:
        return None
    p = (x1 + x2) / (n1 + n2)
    se = math.sqrt(p * (1 - p) * (1 / n1 + 1 / n2))
    if se == 0:
        return None
    z = (x1 / n1 - x2 / n2) / se
    return round(math.erfc(abs(z) / math.sqrt(2)), 4)


def metabase(sql):
    req = urllib.request.Request(
        "https://metabase.wiom.in/api/dataset",
        data=json.dumps({"database": 113, "type": "native", "native": {"query": sql}}).encode(),
        headers={"x-api-key": os.environ["METABASE_API_KEY"], "Content-Type": "application/json"})
    d = json.load(urllib.request.urlopen(req, timeout=240))
    if d.get("error"):
        raise RuntimeError("Metabase: " + str(d["error"])[:300])
    return [c["name"].upper() for c in d["data"]["cols"]], d["data"]["rows"]


# ---------------------------------------------------------------- CleverTap
def pull_shown(cfg, frm, to):
    first, days, raw = {}, collections.defaultdict(set), 0
    ids = [str(c) for c in cfg["campaign_ids"]]
    for rec in ct.export_event("inApp_Shown", frm, to):
        if not any(c in str(ct.props_of(rec).get("campaign_id", "")) for c in ids):
            continue
        w, t = who_of(rec), ts_of(rec)
        if not w or not t:
            continue
        raw += 1
        if w not in first or t < first[w]:
            first[w] = t
        days[t.strftime("%Y-%m-%d")].add(w)
    print(f"  inApp_Shown {ids}: {raw} records, {len(first)} CSPs")
    return first, days, raw


def pull_attempts(cfg, frm, to):
    """-> {csp: dict(first answer)}, raw count. Once per display in the HTML, so a CSP shown on
    several days can attempt again; the FIRST attempt is the one that counts."""
    po, pc = cfg.get("prop_option", "option"), cfg.get("prop_correct", "is_correct")
    out, raw = {}, 0
    for rec in ct.export_event(cfg["event"], frm, to):
        w, t = who_of(rec), ts_of(rec)
        if not w or not t:
            continue
        raw += 1
        if w in out and out[w]["t"] <= t:
            continue
        p = ct.props_of(rec)
        out[w] = {"t": t, "option": str(p.get(po, "")).strip(),
                  "correct": (str(p.get(pc, "")).strip().lower() == "yes") if pc in p else None,
                  "lang": str(p.get("lang", "")).strip() or None,
                  "read": num(p.get("read_seconds")), "quiz": num(p.get("quiz_seconds"))}
    print(f"  {cfg['event']}: {raw} records, {len(out)} CSPs")
    return out, raw


# ---------------------------------------------------------------- impact
def impact(cfg, key, shown_first, att, live):
    m = cfg.get("metric") or {}
    path = here("edu", "metrics", key + ".sql")
    if not os.path.exists(path):
        return {"status": "pending", "why": m.get("pending_reason", "No metric query yet.")}
    if not os.environ.get("METABASE_API_KEY"):
        return {"status": "error", "why": "METABASE_API_KEY not set in this run."}
    pre_days = int(m.get("pre_days", 30))
    sql = open(path, encoding="utf-8").read().replace("{START}", live.strftime("%Y-%m-%d")).replace("{PRE_DAYS}", str(pre_days))
    try:
        cols, rows = metabase(sql)
    except Exception as e:
        return {"status": "error", "why": str(e)[:300]}
    need = {"CSP_ID", "EVENT_TS", "OUTCOME"}
    if not need <= set(cols):
        return {"status": "error", "why": "metric SQL must return CSP_ID, EVENT_TS, OUTCOME; got " + ", ".join(cols)}
    ci, ti, oi = cols.index("CSP_ID"), cols.index("EVENT_TS"), cols.index("OUTCOME")
    return arms(rows, ci, ti, oi, shown_first, att, live, pre_days, m)


def arms(rows, ci, ti, oi, shown_first, att, live, pre_days, m):
    A = {k: {"rows": 0, "hits": 0, "csps": set()} for k in ("attempted", "shown_only", "not_shown", "pre", "att_right", "att_wrong")}

    def add(k, w, o):
        A[k]["rows"] += 1
        A[k]["hits"] += o
        A[k]["csps"].add(w)

    for r in rows:
        w = str(r[ci] or "").strip().lower()
        if not w or w == "a0a0b1":
            continue
        try:
            t = datetime.strptime(str(r[ti])[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        o = 1 if num(r[oi]) else 0
        if w in att:
            ta = att[w]["t"]
            if t >= ta:
                add("attempted", w, o)
                if att[w]["correct"] is not None:
                    add("att_right" if att[w]["correct"] else "att_wrong", w, o)
            elif t >= ta - timedelta(days=pre_days):
                add("pre", w, o)
        elif w in shown_first:
            if t >= shown_first[w]:
                add("shown_only", w, o)
        elif t >= live:
            add("not_shown", w, o)

    base = A["not_shown"]
    out = {"status": "ok", "name": m.get("name", "metric"), "unit": m.get("unit", "events"),
           "window": m.get("window", ""), "good": m.get("good", "up"), "pre_days": pre_days, "arms": []}
    def rate(a):
        return round(100 * a["hits"] / a["rows"], 1) if a["rows"] else None

    labels = [("attempted", "Answered the quiz"), ("att_right", "… answered right"),
              ("att_wrong", "… answered wrong (old belief)"), ("shown_only", "Saw it, didn't answer"),
              ("not_shown", "Not shown (comparison)")]
    for k, lab in labels:
        a = A[k]
        row = {"arm": k, "label": lab, "csps": len(a["csps"]), "rows": a["rows"], "rate": rate(a)}
        if k != "not_shown" and row["rate"] is not None and base["rows"]:
            row["diff_pts"] = round(row["rate"] - rate(base), 1)
            row["p"] = ztest(a["hits"], a["rows"], base["hits"], base["rows"])
        out["arms"].append(row)
    pre, post = A["pre"], A["attempted"]
    out["pre_post"] = {"before": rate(pre), "before_rows": pre["rows"], "after": rate(post), "after_rows": post["rows"],
                       "csps": len(pre["csps"] & post["csps"]),
                       "diff_pts": round(rate(post) - rate(pre), 1) if pre["rows"] and post["rows"] else None,
                       "p": ztest(post["hits"], post["rows"], pre["hits"], pre["rows"])}
    return out


# ---------------------------------------------------------------- build
SHEET_FUNNEL = [("view", "Opened the education"), ("cta_ok", "Tapped ठीक है (read it)"), ("screen", "Reached the quiz"),
                ("answer", "Answered"), ("correct", "Picked the new rule"), ("wrong", "Picked the old belief"),
                ("close", "Closed with ठीक है"), ("lang", "Switched language")]


def pull_sheet(cfg, key):
    """Unique CSPs per step from the creative's Google Sheet tracker (?action=stats, counts only).
    The /exec URL is a secret: EDU_SHEET_URLS = {"<key>": "https://script.google.com/macros/s/.../exec"}."""
    page = cfg.get("sheet_page")
    if not page:
        return None
    try:
        url = json.loads(os.environ.get("EDU_SHEET_URLS") or "{}").get(key)
    except ValueError:
        url = None
    if not url:
        return {"status": "no_url", "why": "EDU_SHEET_URLS secret has no entry for this creative."}
    with urllib.request.urlopen(url + "?action=stats", timeout=60) as r:
        st = json.load(r)
    b = (st.get("by_page") or {}).get(page)
    if b is None:
        return {"status": "error", "why": "page %s not in the tracker" % page}
    ube = b.get("users_by_event") or {}
    days = []
    for d in sorted(b.get("by_day") or {}):
        ev = b["by_day"][d]
        days.append({"date": d, **{e: (ev.get(e) or {}).get("users", 0) for e, _ in SHEET_FUNNEL}})
    return {"status": "ok", "csps": b.get("users", 0), "rows": b.get("rows", 0),
            "funnel": [{"event": e, "label": l, "csps": ube.get(e, 0)} for e, l in SHEET_FUNNEL],
            "events": b.get("events") or {}, "daily": days, "updated": st.get("updated")}


def build(key):
    cfg = json.load(open(here("edu", "campaigns", key + ".json"), encoding="utf-8"))
    ids = [c for c in cfg.get("campaign_ids", []) if c and not str(c).startswith("PASTE")]
    out = {"key": key, "title": cfg.get("title"), "generated": datetime.now(IST).strftime("%Y-%m-%d %H:%M IST"),
           "config": {k: cfg.get(k) for k in ("title", "linear", "live_date", "event", "question", "options",
                                              "correct_option", "old_belief_option", "creative_png", "what", "audience", "sheet_page", "screens", "creative_html")}}
    try:
        out["sheet"] = pull_sheet(cfg, key)
    except Exception as e:                       # the Sheet must never break the CleverTap part
        out["sheet"] = {"status": "error", "why": str(e)[:200]}
    if not ids:
        out["status"] = "not_live"
        out["why"] = "No CleverTap campaign id in the config yet."
        return out
    cfg["campaign_ids"] = ids
    live = datetime.strptime(str(cfg["live_date"]), "%Y%m%d")
    frm, to = str(cfg["live_date"]), datetime.now(IST).strftime("%Y%m%d")
    print(f"[{key}] {frm} -> {to}")
    shown_first, shown_days, shown_raw = pull_shown(cfg, frm, to)
    att_all, att_raw = pull_attempts(cfg, frm, to)
    orphans = len([w for w in att_all if w not in shown_first])
    att = att_all                       # orphans still answered; reported, not hidden

    opts = collections.Counter(a["option"] for a in att.values())
    labels = cfg.get("options") or {}
    correct = [a for a in att.values() if a["correct"] is not None]
    att_days = collections.defaultdict(set)
    for w, a in att.items():
        att_days[a["t"].strftime("%Y-%m-%d")].add(w)
    days = sorted(set(shown_days) | set(att_days))

    out.update({
        "status": "live",
        "reach": {"shown": len(shown_first), "shown_raw": shown_raw, "attempted": len(att), "attempted_raw": att_raw,
                  "correct": sum(1 for a in correct if a["correct"]), "answered_with_correct_prop": len(correct),
                  "attempted_not_shown": orphans},
        "belief": {"options": [{"option": o, "label": labels.get(o, o), "csps": n,
                                "is_correct": o == str(cfg.get("correct_option")),
                                "is_old_belief": o == str(cfg.get("old_belief_option"))} for o, n in sorted(opts.items())],
                   "english": sum(1 for a in att.values() if a["lang"] == "en"),
                   "median_read_seconds": median([a["read"] for a in att.values()]),
                   "median_quiz_seconds": median([a["quiz"] for a in att.values()])},
        "daily": [{"date": d, "shown": len(shown_days.get(d, ())), "attempted": len(att_days.get(d, ()))} for d in days],
        "impact": impact(cfg, key, shown_first, att, live),
    })
    return out


def main():
    keys = sys.argv[1:] or [os.path.basename(p)[:-5] for p in sorted(glob.glob(here("edu", "campaigns", "*.json")))]
    os.makedirs(here("edu", "data"), exist_ok=True)
    index = []
    for key in keys:
        try:
            d = build(key)
        except Exception as e:                       # one broken campaign must not stop the rest
            print(f"[{key}] FAILED: {e}")
            prev = here("edu", "data", key + ".json")
            d = json.load(open(prev)) if os.path.exists(prev) else {"key": key, "status": "error"}
            d["last_error"] = str(e)[:300]
        json.dump(d, open(here("edu", "data", key + ".json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        index.append({"key": key, "title": d.get("title"), "status": d.get("status"), "generated": d.get("generated")})
    if not sys.argv[1:]:
        json.dump(index, open(here("edu", "data", "index.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
